import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest

from pawgrab.engine import access, papers, public_api, verticals
from pawgrab.engine.access import ApiKey
from pawgrab.engine.fusion import canonical_url, fuse, scoped_search
from pawgrab.models.scrape import ScrapeResponse


def _day(ago):
    return datetime.now(UTC) - timedelta(days=ago)


def _rss_item(title, url, ago):
    link = f"http://www.bing.com/news/apiclick.aspx?ref=FexRss&amp;url={url.replace(':', '%3a').replace('/', '%2f')}&amp;c=1"
    date = _day(ago).strftime("%a, %d %b %Y %H:%M:%S GMT")
    return f"<item><title>{title}</title><link>{link}</link><description>About {title}</description><pubDate>{date}</pubDate><News:Source>Mint</News:Source></item>"


_BING = (
    '<?xml version="1.0"?><rss version="2.0" xmlns:News="https://www.bing.com/news"><channel>'
    + _rss_item("Fusion startup raises money", "https://news.example/a", 1)
    + _rss_item("Old fusion record", "https://news.example/old", 40)
    + _rss_item("Celebrity gossip", "https://news.example/gossip", 1)
    + "</channel></rss>"
)
_GDELT = {
    "articles": [
        {"url": "https://www.news.example/a?utm_source=feed", "title": "Fusion startup raises money", "seendate": _day(1).strftime("%Y%m%dT%H%M%SZ"), "domain": "news.example"},
        {"url": "https://other.example/b", "title": "Fusion plant , approved", "seendate": _day(0).strftime("%Y%m%dT%H%M%SZ"), "domain": "other.example"},
    ]
}
_OPENALEX = {
    "id": "https://openalex.org/W1",
    "doi": "https://doi.org/10.1000/ABC",
    "title": "Accurate protein structure prediction with networks",
    "ids": {"openalex": "https://openalex.org/W1", "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/123"},
    "publication_date": "2021-07-15",
    "cited_by_count": 90,
    "authorships": [{"author": {"display_name": "Ada Lovelace"}}],
    "abstract_inverted_index": {"Proteins": [0], "fold": [1]},
    "related_works": ["https://openalex.org/W2"],
}
_RELATED = {"id": "https://openalex.org/W2", "title": "Docking ligands to protein structures", "ids": {}, "publication_date": "2022-01-01", "cited_by_count": 3}
_CROSSREF = {
    "DOI": "10.1000/abc",
    "title": ["Accurate protein structure prediction with networks"],
    "abstract": "<jats:p>Proteins fold into shapes &amp; more.</jats:p>",
    "issued": {"date-parts": [[2021, 7, 5]]},
    "container-title": ["Nature"],
}
_ARXIV = """<?xml version='1.0'?><feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2101.00001v3</id>
<title>Accurate Protein Structure
 Prediction with Networks</title><summary>Preprint.</summary><published>2021-01-01T00:00:00Z</published><author><name>Ada Lovelace</name></author></entry></feed>"""
_JATS = """<?xml version="1.0"?><article><front/><body><sec><title>Results</title><p>Recycling improves accuracy <xref ref-type="bibr">12</xref> markedly.</p>
<p>Training took eleven days on many accelerators.</p></sec></body></article>"""


@pytest.fixture
def apis(monkeypatch):
    """Public APIs answering from a table of host and path to payload."""
    table = {
        "www.bing.com/news/search": _BING,
        "api.gdeltproject.org/api/v2/doc/doc": _GDELT,
        "api.openalex.org/works": {"results": [_OPENALEX]},
        "api.crossref.org/works": {"message": {"items": [_CROSSREF]}},
        "export.arxiv.org/api/query": _ARXIV,
        "www.ebi.ac.uk/europepmc/webservices/rest/search": {"resultList": {"result": []}},
        "www.ebi.ac.uk/europepmc/webservices/rest/PMC123/fullTextXML": _JATS,
    }
    calls = []

    async def api_get(url, params=None, headers=None):
        calls.append((url, params or {}, headers or {}))
        parts = urlsplit(url)
        payload = table.get(parts.netloc + parts.path)
        if payload is None:
            raise RuntimeError(f"{parts.netloc} answered HTTP 404")
        if isinstance(payload, Exception):
            raise payload
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return SimpleNamespace(text=text, json=lambda: json.loads(text))

    monkeypatch.setattr(verticals, "api_get", api_get)
    monkeypatch.setattr(papers, "api_get", api_get)
    table["calls"] = calls
    return table


async def _search(client, **body):
    resp = await client.post("/search", json={"scrape": False, **body})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_news_is_dated_merged_and_filtered(client, apis):
    body = await _search(client, query="fusion energy", vertical="news", time_range="week")
    first, second = body["search_results"]
    assert first["link"] == "https://news.example/a" and first["engines"] == ["bing", "gdelt"] and first["source"] == "Mint"
    assert first["published_at"][:10] == _day(1).date().isoformat() and first["position"] == 1
    assert second["title"] == "Fusion plant, approved"
    assert body["served_by"] == ["bing_news", "gdelt"]


async def test_news_by_date_puts_the_newest_first(client, apis):
    body = await _search(client, query="fusion", vertical="news", sort="date")
    dates = [r["published_at"] for r in body["search_results"]]
    assert dates == sorted(dates, reverse=True) and len(dates) == 3


async def test_one_dead_source_is_reported_and_all_dead_is_an_error(client, apis):
    apis["api.gdeltproject.org/api/v2/doc/doc"] = ConnectionError("reset")
    body = await _search(client, query="fusion", vertical="news")
    assert body["unresponsive_engines"] == ["gdelt"] and len(body["search_results"]) == 2
    apis["www.bing.com/news/search"] = "<!DOCTYPE x><html>"
    resp = await client.post("/search", json={"query": "fusion", "vertical": "news"})
    assert resp.status_code == 502 and resp.json()["code"] == "search_failed"


async def test_copies_of_a_paper_become_one_record(client, apis):
    (paper,) = (await _search(client, query="protein structure prediction", vertical="papers"))["search_results"]
    assert paper["engines"] == ["arxiv", "crossref", "openalex"]
    assert paper["ids"] == {"doi": "10.1000/abc", "openalex": "W1", "pmcid": "PMC123", "arxiv": "2101.00001"}
    assert paper["abstract"] == "Proteins fold into shapes & more."
    assert paper["published_at"] == "2021-07-15" and paper["citation_count"] == 90 and paper["source"] == "Nature"


async def test_paper_dates_reach_every_index(client, apis):
    await _search(client, query="protein folding", vertical="papers", from_date="2020-01-01", to_date="2020-12-31")
    sent = " ".join(str(params) for _, params, _ in apis["calls"])
    for part in ("from_publication_date:2020-01-01", "until-pub-date:2020-12-31", "submittedDate:[202001010000 TO 202012312359]", "FIRST_PDATE:[2020-01-01 TO 2020-12-31]"):
        assert part in sent


async def test_reading_inside_a_paper(client, apis):
    apis["api.openalex.org/works/pmcid:PMC123"] = _OPENALEX
    apis["www.ebi.ac.uk/europepmc/webservices/rest/search"] = {"resultList": {"result": [{"title": "Accurate protein structure prediction with networks", "pmcid": "PMC123"}]}}
    body = (await client.get("/papers", params={"id": "pmcid:PMC123", "query": "does recycling improve accuracy", "limit": 1})).json()
    assert body["full_text"] is True and body["paper"]["ids"]["doi"] == "10.1000/abc"
    assert body["passages"][0]["text"].endswith("Recycling improves accuracy markedly.")


async def test_paper_without_open_text_is_searched_by_abstract(client, apis):
    apis["api.openalex.org/works/doi:10.1000/abc"] = {**_OPENALEX, "ids": {}}
    apis["api.crossref.org/works/10.1000/abc"] = {"message": _CROSSREF}
    body = (await client.get("/papers", params={"id": "https://doi.org/10.1000/ABC", "query": "how do proteins fold into shapes"})).json()
    assert body["full_text"] is False and "Proteins fold" in body["passages"][0]["text"]


async def test_unknown_and_unreachable_papers_differ(client, apis):
    assert (await client.get("/papers", params={"id": "doi:10.1000/none"})).status_code == 404
    assert (await client.get("/papers", params={"id": "not an id"})).status_code == 422
    apis["api.openalex.org/works/doi:10.1000/none"] = RuntimeError("api.openalex.org answered HTTP 429")
    assert (await client.get("/papers", params={"id": "doi:10.1000/none"})).status_code == 502


async def test_related_papers_leave_out_the_paper_itself(client, apis):
    apis["api.openalex.org/works/openalex"] = None
    apis["api.openalex.org/works/W1"] = _OPENALEX
    apis["api.openalex.org/works"] = {"results": [_OPENALEX, _RELATED]}
    body = (await client.get("/papers/related", params={"id": "openalex:W1", "query": "ligand docking"})).json()
    assert [r["paper_id"] for r in body["results"]] == ["openalex:W2"]
    await client.get("/papers/related", params={"id": "openalex:W1", "mode": "citations"})
    assert apis["calls"][-1][1]["filter"] == "cites:W1"


@pytest.mark.parametrize(
    ("text", "ref"),
    [
        ("arxiv:1706.03762v5", ("arxiv", "1706.03762")),
        ("https://arxiv.org/pdf/1706.03762.pdf", ("arxiv", "1706.03762")),
        ("doi:10.48550/arXiv.1706.03762", ("arxiv", "1706.03762")),
        ("hep-th/9901001", ("arxiv", "hep-th/9901001")),
        ("PMC8371605", ("pmcid", "PMC8371605")),
        ("pmid: 34265844", ("pmid", "34265844")),
        ("https://doi.org/10.1038/S41586-021-03819-2", ("doi", "10.1038/s41586-021-03819-2")),
        ("https://www.nature.com/articles/10.1038/x1", ("doi", "10.1038/x1")),
        ("12345", None),
        ("http://169.254.169.254/", None),
    ],
)
def test_paper_refs(text, ref):
    assert papers.paper_ref(text) == ref


async def test_developer_search_reads_each_source(client, apis, monkeypatch):
    monkeypatch.setattr(verticals.settings, "github_token", "sekret")
    repo = {
        "full_name": "a/httpx-retries",
        "html_url": "https://github.com/a/httpx-retries",
        "description": "Retry layer",
        "stargazers_count": 7,
        "pushed_at": "2026-01-01T00:00:00Z",
    }
    issue = {"title": "Retry httpx on 429", "html_url": "https://github.com/a/b/issues/1", "body": None, "state": "open"}
    question = {"title": "Retry with &quot;httpx&quot;", "link": "https://stackoverflow.com/questions/1/x", "body": "<p>How?</p>", "creation_date": 1703030400, "score": 4}
    npm = {"package": {"name": "left-pad", "description": "pads"}, "downloads": {"monthly": 1}}
    apis.update(
        {
            "api.github.com/search/repositories": {"items": [repo]},
            "api.github.com/search/issues": {"items": [issue]},
            "api.stackexchange.com/2.3/search/advanced": {"items": [question]},
            "registry.npmjs.org/-/v1/search": {"objects": [npm]},
            "crates.io/api/v1/crates": {"crates": []},
            "pypi.org/pypi/httpx/json": {"info": {"name": "httpx", "summary": "HTTP client", "version": "1.0"}, "urls": []},
        }
    )
    body = await _search(client, query="how to retry httpx", vertical="developer", developer_types=["repos", "issues", "questions", "packages"], num_results=10)
    found = {r["type"]: r for r in body["search_results"]}
    assert set(found) == {"repo", "issue", "question", "package"} and found["package"]["title"] == "httpx"
    assert found["question"]["title"] == 'Retry with "httpx"' and found["question"]["published_at"] == "2023-12-20T00:00:00Z"
    github = [(params["q"], headers["Authorization"]) for url, params, headers in apis["calls"] if "github" in url]
    assert github == [("is:public retry httpx", "Bearer sekret"), ("is:issue is:public retry httpx", "Bearer sekret")]
    assert "sekret" not in json.dumps(body)


async def test_government_results_come_from_official_hosts(client, apis, monkeypatch):
    links = ["https://www.faa.gov/uas", "https://drone-gov.example/uas", "https://faa.gov.evil.example/uas"]
    web = AsyncMock(return_value={"results": [{"title": "Drone rules", "snippet": "", "link": u, "engines": ["bing"]} for u in links]})
    monkeypatch.setattr("pawgrab.api.search.run_search", web)
    document = {"title": "Drone rule", "html_url": "https://www.federalregister.gov/d/1", "publication_date": "2026-04-16", "agencies": [{"name": "FAA"}], "type": "Rule"}
    apis["www.federalregister.gov/api/v1/documents.json"] = {"results": [document]}
    body = await _search(client, query="drone rules", vertical="government")
    assert {r["link"] for r in body["search_results"]} == {"https://www.faa.gov/uas", "https://www.federalregister.gov/d/1"}
    assert "site:gov" in web.call_args.args[0]


@pytest.mark.parametrize("extra", [{"vertical": "government", "region": "fr-fr"}, {"vertical": "developer", "developer_types": ["docs"]}])
async def test_time_range_keeps_undated_web_results(client, apis, monkeypatch, extra):
    page = {"title": "Drone rules", "snippet": "", "link": "https://docs.aviation.gouv.fr/a", "engines": ["bing"]}
    web = AsyncMock(return_value={"results": [page]})
    monkeypatch.setattr("pawgrab.api.search.run_search", web)
    body = await _search(client, query="drone rules", time_range="year", **extra)
    assert len(body["search_results"]) == 1 and web.call_args.kwargs["time_range"] == "year"


async def test_exact_dates_leave_out_undated_web_results(client, apis, monkeypatch):
    page = {"title": "Drone rules", "snippet": "", "link": "https://www.aviation.gouv.fr/a", "engines": ["bing"]}
    monkeypatch.setattr("pawgrab.api.search.run_search", AsyncMock(return_value={"results": [page]}))
    body = await _search(client, query="drone rules", vertical="government", region="fr-fr", from_date="2026-01-01")
    assert body["search_results"] == []


async def test_a_malformed_link_does_not_fail_the_search(client, apis):
    apis["api.gdeltproject.org/api/v2/doc/doc"] = {"articles": [{"url": "https://[bad", "title": "Fusion news"}]}
    body = await _search(client, query="fusion", vertical="news")
    assert len(body["search_results"]) == 2 and all("[" not in r["link"] for r in body["search_results"])


async def test_search_operators_cannot_undo_the_public_filter(client, apis, monkeypatch):
    apis["api.github.com/search/repositories"] = {"items": []}
    await _search(client, query="secret OR notes NOT", vertical="developer", developer_types=["repos"])
    assert apis["calls"][0][1]["q"] == "is:public secret notes"


@pytest.mark.parametrize(
    ("url", "official"),
    [
        ("https://www.gov.uk/x", True),
        ("https://soumu.go.jp", True),
        ("https://navy.mil", True),
        ("https://my-gov.com", False),
        ("https://gov.example.com", False),
        ("https://a.go.it", False),
    ],
)
def test_official_hosts(url, official):
    assert verticals.is_official(url) is official


async def test_several_queries_are_fused_without_duplicates(client, monkeypatch):
    serps = {
        "a": ["https://x.example/1", "https://shared.example/p?utm_source=q"],
        "b": ["https://y.example/2", "http://www.shared.example/p/"],
    }

    async def web(query, **params):
        if query == "broken":
            raise ConnectionError
        return {"results": [{"title": "", "link": u, "snippet": "", "engines": ["bing"]} for u in serps[query]], "suggestions": ["s"], "answers": [query]}

    monkeypatch.setattr("pawgrab.api.search.run_search", web)
    body = await _search(client, query="a", queries=["b", "a", "broken"])
    links = [r["link"] for r in body["search_results"]]
    assert links == ["https://shared.example/p?utm_source=q", "https://x.example/1", "https://y.example/2"]
    assert body["search_results"][0]["queries"] == ["a", "b"] and body["suggestions"] == ["s"] and body["answers"] == ["a", "b"]


async def test_highlights_without_page_content(client, monkeypatch):
    results = [{"title": "", "link": u, "snippet": "", "engines": ["bing"]} for u in ("https://ok.example", "https://down.example")]
    monkeypatch.setattr("pawgrab.api.search.run_search", AsyncMock(return_value={"results": results, **verticals._envelope([], 1), **{"results": results}}))

    async def scrape(url, formats, **kwargs):
        if "down" in url:
            raise TimeoutError
        return ScrapeResponse(success=True, url=url, markdown="# Fees", text="Fees\n\nA drone registration costs five dollars.\n\nThe canteen opens at nine every day.")

    monkeypatch.setattr("pawgrab.api.search.scrape_url", scrape)
    monkeypatch.setattr("pawgrab.api.search.try_browser_pool", AsyncMock(return_value=None))
    monkeypatch.setattr("pawgrab.api.search.try_proxy_pool", AsyncMock(return_value=None))
    body = await _search(client, query="drone registration costs", highlights=True)
    assert body["success"] is True and body["results"] == [] and body["failed_urls"] == []
    assert body["search_results"][0]["highlights"] == ["Fees\n\nA drone registration costs five dollars."]
    assert body["search_results"][1]["highlights"] == []
    scraped = await _search(client, query="drone registration costs", highlights=True, scrape=True)
    assert scraped["results"][0]["markdown"] == "# Fees" and scraped["results"][0]["text"] is None
    assert scraped["failed_urls"] == ["https://down.example"]


async def test_domain_scope_asks_the_engine_then_falls_back():
    asked = []

    async def web(query, num_results, **params):
        asked.append((query, num_results))
        links = [] if "site:" in query else ["https://a.example/1", "https://docs.b.example/2"]
        return {"results": [{"link": u} for u in links]}

    serp = await scoped_search(web, "fees", num_results=2, include=["https://www.B.example/path", "c.example"], exclude=["d.example"])
    assert [r["link"] for r in serp["results"]] == ["https://docs.b.example/2"]
    assert asked == [("fees (site:b.example OR site:c.example) -site:d.example", 6), ("fees b.example c.example", 6)]


@pytest.mark.parametrize(
    "body",
    [
        {"sort": "date"},
        {"from_date": "2026-01-01"},
        {"vertical": "news", "from_date": "2026-02-01", "to_date": "2026-01-01"},
        {"vertical": "news", "category": "images"},
        {"vertical": "news", "developer_types": ["repos"]},
        {"queries": ["1", "2", "3", "4", "5"]},
        {"include_domains": [" "]},
    ],
)
async def test_search_options_that_do_not_fit_are_rejected(client, body):
    assert (await client.post("/search", json={"query": "q", **body})).status_code == 422


def test_fusion_joins_records_through_any_shared_key():
    rankings = [[{"id": ["a"], "snippet": "x"}, {"id": ["b"]}], [{"id": ["c", "a"], "snippet": "longer"}, {"id": ["c"]}]]
    first, second = fuse(rankings, lambda item: item["id"])
    assert first["snippet"] == "longer" and first["score"] == round(2 / 61, 5)
    assert second["id"] == ["b"]


def test_canonical_urls():
    assert canonical_url("http://www.A.example:80/x/?b=1&utm_medium=y#z") == canonical_url("https://a.example/x?b=1")
    assert canonical_url("https://a.example/x?b=1") != canonical_url("https://a.example/x?b=2")
    assert canonical_url("https://a.example:8443/") != canonical_url("https://a.example/")
    assert canonical_url("http://[bad") == "http://[bad"


async def test_slow_apis_are_spaced_out_and_never_queued_for_long(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(round(seconds))

    monkeypatch.setattr(public_api, "_next_slot", {})
    monkeypatch.setattr(public_api.asyncio, "sleep", sleep)
    for _ in range(3):
        await public_api.pace("export.arxiv.org", 8)
    assert waits == [0, 3, 6]
    with pytest.raises(RuntimeError, match="rate limited"):
        await public_api.pace("export.arxiv.org", 8)


async def test_a_key_gets_no_results_from_refused_domains(client, apis):
    apis["api.openalex.org/works/W1"] = _OPENALEX
    apis["api.openalex.org/works"] = {"results": [_OPENALEX, _RELATED]}
    apis["api.openalex.org/works/doi:10.48550/arxiv.2101.00001"] = {**_OPENALEX, "doi": "https://doi.org/10.48550/arxiv.2101.00001", "ids": {}}
    with access.acting_as(ApiKey(id="k", blocked_domains=("news.example", "arxiv.org", "openalex.org"))):
        news = await _search(client, query="fusion", vertical="news")
        found = await _search(client, query="protein structure prediction", vertical="papers")
        paper = await client.get("/papers", params={"id": "arxiv:2101.00001"})
        related = await client.get("/papers/related", params={"id": "openalex:W1"})
    assert [r["link"] for r in news["search_results"]] == ["https://other.example/b"]
    assert found["search_results"][0]["engines"] == ["crossref", "openalex"]
    assert (paper.status_code, paper.json()["code"]) == (403, "domain_not_allowed")
    assert related.status_code == 200 and related.json()["results"] == []


async def test_a_key_with_an_allow_list_can_still_reach_the_search_apis(monkeypatch):
    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, **kwargs):
            return SimpleNamespace(status_code=200, url=url, headers={})

    monkeypatch.setattr(public_api, "AsyncSession", Session)
    monkeypatch.setattr("pawgrab.utils.url_safety._resolve", AsyncMock(return_value=["93.184.216.34"]))
    with access.acting_as(ApiKey(id="k", allowed_domains=("example.org",))):
        assert (await public_api.api_get("https://api.openalex.org/works")).status_code == 200
