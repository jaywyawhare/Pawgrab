import pytest

from pawgrab.engine import index, robots, sitemap
from tests.test_sitemap import _urlset, _Web

_MAP = """<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
<url><loc>https://example.com/blog/one</loc><lastmod>2026-01-02</lastmod><news:news><news:title>First post</news:title></news:news></url>
<url><loc>https://example.com/blog/two?ref=a</loc><lastmod>2026-02-03</lastmod></url>
<url><loc>https://example.com/blog/two?ref=b</loc></url>
<url><loc>https://example.com/shop/item</loc></url>
<url><loc>http://[broken/</loc></url>
</urlset>"""
_HOME = """<html><head><title>Example</title><meta name="description" content="A shop"></head>
<body><a href="/">Home</a><a href="/about">About us</a><a href="/blog/one">x</a></body></html>"""


@pytest.fixture
def site(monkeypatch, fake_redis):
    robots.clear_cache()
    web = _Web({"https://example.com/sitemap.xml": _MAP, "https://example.com/": _HOME})
    monkeypatch.setattr(sitemap, "AsyncSession", lambda **kwargs: web)
    monkeypatch.setattr(robots, "AsyncSession", lambda **kwargs: web)
    yield web
    robots.clear_cache()


async def _map(client, **options):
    resp = await client.post("/map", json={"url": "https://example.com", **options})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["total"] == len(data["urls"])
    return data


async def test_sitemap_modes(client, site):
    default, only = await _map(client), await _map(client, sitemap="only")
    assert default["urls"] == only["urls"] and len(only["urls"]) == 4 and default["links"] is None
    skip = await _map(client, sitemap="skip")
    assert skip["source"] == "crawl" and skip["urls"] == ["https://example.com/", "https://example.com/about", "https://example.com/blog/one"]
    both = await _map(client, sitemap="include")
    assert both["source"] == "sitemap+crawl" and set(both["urls"]) == set(skip["urls"]) | set(only["urls"])
    site.pages.pop("https://example.com/sitemap.xml")
    assert (await _map(client, sitemap="only"))["urls"] == []


async def test_path_patterns_apply_before_the_limit(client, site):
    data = await _map(client, include_path_patterns=["^/shop/"], limit=1)
    assert data["urls"] == ["https://example.com/shop/item"]
    data = await _map(client, exclude_path_patterns=["^/blog/"], sitemap="include")
    assert not any("/blog/" in url for url in data["urls"])
    assert (await client.post("/map", json={"url": "https://example.com", "include_path_patterns": ["("]})).status_code == 422


async def test_query_strings_can_be_ignored(client, site):
    data = await _map(client, ignore_query_parameters=True, include_metadata=True)
    assert data["urls"] == ["https://example.com/blog/one", "https://example.com/blog/two", "https://example.com/shop/item"]
    assert data["links"][1]["lastmod"] == "2026-02-03"


async def test_metadata_from_sitemap_links_and_index(client, site):
    await index.upsert("https://example.com/shop/item", "Some text", "Red shoe", "Comfortable")
    data = await _map(client, sitemap="include", include_metadata=True)
    links = {link["url"]: (link["title"], link["description"], link["lastmod"]) for link in data["links"]}
    assert [link["url"] for link in data["links"]] == data["urls"]
    assert links["https://example.com/"] == ("Example", "A shop", None)
    assert links["https://example.com/about"] == ("About us", None, None)
    assert links["https://example.com/blog/one"] == ("First post", None, "2026-01-02")
    assert links["https://example.com/shop/item"] == ("Red shoe", "Comfortable", None)


async def test_search_uses_link_titles(client, site):
    assert (await _map(client, sitemap="skip", search="about us"))["urls"][0] == "https://example.com/about"


async def test_filter_reaches_past_a_large_first_sitemap(client, site):
    site.pages["https://example.com/sitemap.xml"] = (
        "<sitemapindex><sitemap><loc>https://example.com/1.xml</loc></sitemap><sitemap><loc>https://example.com/2.xml</loc></sitemap></sitemapindex>"
    )
    site.pages["https://example.com/1.xml"] = _urlset(*[f"https://example.com/p/{i}" for i in range(12_000)])
    site.pages["https://example.com/2.xml"] = _urlset("https://example.com/rare")
    assert (await _map(client, include_path_patterns=["^/rare$"], limit=5))["urls"] == ["https://example.com/rare"]


async def test_map_joins_pages_that_differ_only_in_a_trailing_slash(client, site):
    site.pages["https://example.com/sitemap.xml"] = "<urlset><url><loc>https://example.com/about/</loc><lastmod>2026-01-01</lastmod></url></urlset>"
    data = await _map(client, sitemap="include", include_metadata=True)
    about = [link for link in data["links"] if "about" in link["url"]]
    assert [(link["url"], link["lastmod"]) for link in about] == [("https://example.com/about/", "2026-01-01")]
    assert about[0]["title"]


async def test_map_leaves_out_oversized_addresses(client, site):
    site.pages["https://example.com/sitemap.xml"] = _urlset("https://example.com/ok", "https://example.com/" + "a" * 5_000)
    assert (await _map(client))["urls"] == ["https://example.com/ok"]
    site.pages["https://example.com"] = site.pages["https://example.com/"] = f'<base href="https://example.com/{"A" * 50_000}/"><a href="x">x</a><a href="/{"B" * 5_000}">y</a>'
    assert (await _map(client, sitemap="skip"))["urls"] == ["https://example.com/x"]
