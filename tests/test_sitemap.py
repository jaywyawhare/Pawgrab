import gzip
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pawgrab.engine import robots, sitemap
from pawgrab.engine.sitemap import _parse_sitemap, discover_urls
from pawgrab.utils.url_safety import SSRFError


class TestParseSitemapXml:
    def test_basic_urlset(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://example.com/page1</loc></url>
  <url><loc>https://example.com/page2</loc></url>
</urlset>"""
        urls = _parse_sitemap(xml)[1]
        assert "https://example.com/page1" in urls
        assert "https://example.com/page2" in urls

    def test_sitemap_index(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://example.com/sitemap1.xml</loc></sitemap>
  <sitemap><loc>https://example.com/sitemap2.xml</loc></sitemap>
</sitemapindex>"""
        urls = _parse_sitemap(xml)[1]
        assert "https://example.com/sitemap1.xml" in urls
        assert "https://example.com/sitemap2.xml" in urls

    def test_without_namespace(self):
        xml = """<?xml version="1.0"?><urlset><url><loc>https://example.com/a</loc></url></urlset>"""
        assert "https://example.com/a" in _parse_sitemap(xml)[1]

    def test_invalid_xml_returns_empty(self):
        assert _parse_sitemap("not xml at all")[1] == []

    def test_empty_xml_returns_empty(self):
        assert _parse_sitemap("")[1] == []

    def test_strips_whitespace_from_urls(self):
        xml = """<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>  https://example.com/spaced  </loc></url>
</urlset>"""
        assert "https://example.com/spaced" in _parse_sitemap(xml)[1]


class TestDiscoverUrls:
    async def test_discover_from_sitemap(self):
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = """<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://example.com/page1</loc></url>
  <url><loc>https://example.com/page2</loc></url>
</urlset>"""
        mock_session.get = AsyncMock(return_value=mock_resp)
        with patch("pawgrab.engine.sitemap.AsyncSession", return_value=mock_session):
            urls, source = await discover_urls("https://example.com")
        assert source == "sitemap"
        assert "https://example.com/page1" in urls
        assert "https://example.com/page2" in urls

    async def test_falls_back_to_homepage(self):
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        sitemap_resp = MagicMock(status_code=404)
        homepage_resp = MagicMock(
            status_code=200,
            text="""<html><body>
  <a href="/about">About</a>
  <a href="https://example.com/blog">Blog</a>
  <a href="https://other.com/link">External</a>
</body></html>""",
        )
        mock_session.get = AsyncMock(side_effect=[sitemap_resp, sitemap_resp, sitemap_resp, homepage_resp])
        with patch("pawgrab.engine.sitemap.AsyncSession", return_value=mock_session):
            urls, source = await discover_urls("https://example.com")
        assert source == "crawl"
        assert any("example.com" in u for u in urls)
        assert not any("other.com" in u for u in urls)

    async def test_filters_subdomains(self):
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_resp = MagicMock(
            status_code=200,
            text="""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://example.com/page</loc></url>
  <url><loc>https://sub.example.com/other</loc></url>
</urlset>""",
        )
        mock_session.get = AsyncMock(return_value=mock_resp)
        with patch("pawgrab.engine.sitemap.AsyncSession", return_value=mock_session):
            urls, _ = await discover_urls("https://example.com", include_subdomains=False)
        assert "https://example.com/page" in urls
        assert "https://sub.example.com/other" not in urls


class TestSitemapIndexRecursion:
    def test_parse_distinguishes_index_from_urlset(self):
        index = """<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <sitemap><loc>https://example.com/sm1.xml</loc></sitemap>
          <sitemap><loc>https://example.com/sm2.xml</loc></sitemap>
        </sitemapindex>"""
        kind, locs = _parse_sitemap(index)
        assert kind == "index"
        assert locs == ["https://example.com/sm1.xml", "https://example.com/sm2.xml"]
        urlset = """<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <url><loc>https://example.com/a</loc></url>
        </urlset>"""
        kind, locs = _parse_sitemap(urlset)
        assert kind == "urlset"
        assert locs == ["https://example.com/a"]

    def test_doctype_rejected(self):
        evil = '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><urlset><url><loc>x</loc></url></urlset>'
        kind, locs = _parse_sitemap(evil)
        assert locs == []

    async def test_index_recursion_yields_page_urls(self):
        index_xml = """<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <sitemap><loc>https://example.com/child.xml</loc></sitemap>
        </sitemapindex>"""
        child_xml = """<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <url><loc>https://example.com/real-page-1</loc></url>
          <url><loc>https://example.com/real-page-2</loc></url>
        </urlset>"""
        responses = {
            "https://example.com/sitemap.xml": index_xml,
            "https://example.com/child.xml": child_xml,
        }
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        async def fake_get(url, **kwargs):
            body = responses.get(url)
            return MagicMock(status_code=200 if body else 404, text=body or "")

        mock_session.get = fake_get
        with patch("pawgrab.engine.sitemap.AsyncSession", return_value=mock_session):
            urls, source = await discover_urls("https://example.com")
        assert source == "sitemap"

        assert "https://example.com/real-page-1" in urls
        assert "https://example.com/real-page-2" in urls
        assert "https://example.com/child.xml" not in urls


class _Web:
    def __init__(self, pages):
        self.pages = pages
        self.fetched = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kwargs):
        self.fetched.append(url)
        page = self.pages.get(url, (404, {}))
        status, headers = page if isinstance(page, tuple) else (200, {})
        body = page if isinstance(page, (str, bytes)) else ""
        content = body if isinstance(body, bytes) else body.encode()
        return MagicMock(status_code=status, headers=headers, content=content, text=content.decode("utf-8", "replace"), primary_ip="93.184.216.34")


def _urlset(*urls):
    return "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"


@pytest.fixture
def discover(monkeypatch):
    robots.clear_cache()

    async def _run(pages, url="https://example.com", **kwargs):
        web = _Web(pages)

        monkeypatch.setattr(sitemap, "AsyncSession", lambda **kwargs: web)
        monkeypatch.setattr(robots, "AsyncSession", lambda **kwargs: web)
        urls, source = await sitemap.discover_urls(url, **kwargs)
        return urls, source, web

    yield _run
    robots.clear_cache()


async def test_sitemap_declared_in_robots_is_used(discover):
    pages = {"https://example.com/robots.txt": "Sitemap: https://example.com/maps/all.xml", "https://example.com/maps/all.xml": _urlset("https://example.com/a")}
    assert (await discover(pages))[:2] == (["https://example.com/a"], "sitemap")


async def test_gzipped_sitemap_is_read(discover):
    pages = {"https://example.com/sitemap.xml": "<sitemapindex><sitemap><loc>https://example.com/1.xml.gz</loc></sitemap></sitemapindex>"}
    pages["https://example.com/1.xml.gz"] = gzip.compress(_urlset("https://example.com/a").encode())
    assert (await discover(pages))[0] == ["https://example.com/a"]


async def test_www_sitemap_entries_belong_to_the_bare_domain(discover):
    urls, source, _ = await discover({"https://example.com/sitemap.xml": _urlset("https://www.example.com/a")})
    assert (urls, source) == (["https://www.example.com/a"], "sitemap")


async def test_subdomain_scope_excludes_lookalike_hosts(discover):
    pages = {"https://example.com/sitemap.xml": _urlset("https://docs.example.com/a", "https://notexample.com/b")}
    assert (await discover(pages, include_subdomains=True))[0] == ["https://docs.example.com/a"]


async def test_sitemap_cannot_reach_private_addresses(discover):
    index = "<sitemapindex><sitemap><loc>http://169.254.169.254/x</loc></sitemap><sitemap><loc>https://example.com/r.xml</loc></sitemap></sitemapindex>"
    pages = {"https://example.com/sitemap.xml": index, "https://example.com/r.xml": (302, {"location": "http://10.0.0.1/s.xml"})}
    _, _, web = await discover(pages)
    assert not any("169.254" in u or "10.0.0.1" in u for u in web.fetched)


async def test_homepage_links_keep_queries_and_relative_paths(discover):
    pages = {"https://example.com/blog/": "<a href='post.html'>p</a><a href='/item?id=1'>1</a><a href='/item?id=2'>2</a>"}
    urls, source, _ = await discover(pages, url="https://example.com/blog/")
    assert source == "crawl"
    assert urls == ["https://example.com/blog/post.html", "https://example.com/item?id=1", "https://example.com/item?id=2"]


async def test_private_start_url_is_refused(discover):
    with pytest.raises(SSRFError):
        await discover({}, url="http://192.168.0.1/")
