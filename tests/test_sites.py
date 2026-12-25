import asyncio
import json
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from pawgrab.config import settings
from pawgrab.engine import public_api
from pawgrab.engine.sites import http, reference
from pawgrab.engine.sites.apps import read_play_app
from pawgrab.engine.sites.registry import PARSERS, find_parser
from tests.conftest import LocalHandler


@pytest.fixture
def service(monkeypatch):
    """Answer API requests by address prefix, and record the addresses asked for."""
    answers: dict[str, tuple[int, object]] = {}
    asked: list[str] = []

    async def download(url, host):
        asked.append(url)
        prefix = max((p for p in answers if url.startswith(p)), key=len, default=None)
        status, body = answers[prefix] if prefix else (404, "")
        return status, body.encode() if isinstance(body, str) else json.dumps(body).encode()

    monkeypatch.setattr(http, "_download", download)
    monkeypatch.setattr(public_api, "_GAPS", {})
    reference._places.clear()
    yield SimpleNamespace(answers=answers, asked=asked)
    reference._places.clear()


async def extract(client, url, **extra):
    resp = await client.post("/extract/site", json={"url": url, **extra})
    return resp.status_code, resp.json()


def test_every_example_is_routed_to_its_own_parser():
    assert {p.name: getattr(find_parser(p.example), "name", None) for p in PARSERS} == {p.name: p.name for p in PARSERS}


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://apps.apple.com/app/id324715238", "appstore_app"),
        ("https://www.npmjs.com/package/@babel/core/v/7.0.0", "npm_package"),
        ("https://hub.docker.com/r/grafana/grafana/tags", "docker_image"),
        ("https://de.m.wikipedia.org/wiki/K%C3%B6ln", "wikipedia_article"),
        ("https://math.stackexchange.com/questions/11/title", "stackexchange_question"),
        ("https://arxiv.org/pdf/hep-th/9901001v2.pdf", "arxiv_paper"),
        ("https://news.ycombinator.com/", "hackernews_list"),
        ("https://fosstodon.org/users/a/statuses/99", "mastodon_post"),
        ("https://pypi.org.evil.example/project/requests/", None),
        ("https://pypi.org/user/someone/", None),
        ("https://news.ycombinator.com/item?id=1%3Bx", None),
        ("https://npmjs.com/package/../../-/all", None),
        ("https://user@mastodon.social/@a/1", None),
        ("https://example.com/post", None),
        ("https://news.ycombinator.com/front?day=2020-01-01", None),
        ("https://news.ycombinator.com/newest?next=9&n=31", None),
        ("https://github.com/psf/requests/releases.atom", "feed"),
        ("https://www.reddit.com/r/python/.rss", "feed"),
    ],
)
def test_routing_of_variants_and_lookalikes(url, name):
    assert getattr(find_parser(url), "name", None) == name


async def test_sites_are_listed(client):
    body = (await client.get("/extract/sites")).json()
    assert body["count"] == len(body["parsers"]) == len(PARSERS)
    assert {"name", "description", "example"} == set(body["parsers"][0])


async def test_requests_no_parser_can_serve(client):
    status, body = await extract(client, "https://example.com/post")
    assert (status, body["code"]) == (422, "validation_error")
    status, body = await extract(client, "https://pypi.org/project/requests/", parser="nope")
    assert (status, body["error"]) == (422, "Unknown parser 'nope'")
    status, body = await extract(client, "https://pypi.org/project/requests/", parser="npm_package")
    assert status == 422
    assert "does not handle" in body["error"]


@pytest.mark.parametrize(
    ("answer", "status", "code"),
    [
        ((404, ""), 404, "resource_not_found"),
        ((429, ""), 429, "rate_limited"),
        ((500, ""), 502, "fetch_failed"),
        ((200, "<html>maintenance</html>"), 502, "extraction_failed"),
        ((200, {"unexpected": True}), 502, "extraction_failed"),
        ((200, []), 502, "extraction_failed"),
    ],
)
async def test_failures_of_a_service_are_told_apart(client, service, answer, status, code):
    service.answers["https://pypi.org/pypi/requests/json"] = answer
    got, body = await extract(client, "https://pypi.org/project/requests/")
    assert (got, body["code"]) == (status, code)


async def test_pypi_package(client, service):
    info = {
        "name": "demo",
        "version": "1.0",
        "author": None,
        "author_email": 'Ann Lee <ann@x.org>, "Bo, Jr" <bo@x.org>',
        "keywords": "http, web",
        "requires_dist": None,
        "license_expression": "MIT",
    }
    file = {
        "filename": "demo-1.0.tar.gz",
        "packagetype": "sdist",
        "size": 9,
        "url": "https://files.example/d",
        "digests": {"sha256": "ab"},
        "upload_time_iso_8601": "2026-01-02T00:00:00Z",
    }
    service.answers["https://pypi.org/pypi/demo/1.0/json"] = (200, {"info": info, "urls": [file]})
    status, body = await extract(client, "https://pypi.org/project/demo/1.0/")
    data = body["data"]
    assert (status, body["parser"]) == (200, "pypi_package")
    assert (data["license"], data["keywords"], data["dependencies"], data["versions"]) == ("MIT", ["http", "web"], [], None)
    assert (data["published_at"], data["files"][0]["sha256"]) == ("2026-01-02T00:00:00Z", "ab")


async def test_npm_scoped_package_survives_missing_download_counts(client, service):
    service.answers["https://registry.npmjs.org/@acme%2Fui/2.0.0"] = (
        200,
        {"name": "@acme/ui", "version": "2.0.0", "license": {"type": "MIT"}, "maintainers": [{"name": "ann"}, "bad"]},
    )
    service.answers["https://registry.npmjs.org/-/package/@acme%2Fui/dist-tags"] = (200, {"latest": "3.0.0"})
    status, body = await extract(client, "https://www.npmjs.com/package/@acme/ui/v/2.0.0")
    assert status == 200, body
    data = body["data"]
    assert (data["version"], data["license"], data["maintainers"], data["weekly_downloads"]) == ("2.0.0", "MIT", ["ann"], None)


async def test_appstore_reviews_are_paged_and_limited(client, service):
    def entry(n):
        return {"id": {"label": str(n)}, "im:rating": {"label": "4"}, "title": {"label": "ok"}, "content": {"label": "fine"}, "author": {"name": {"label": "ann"}}}

    feed = "https://itunes.apple.com/de/rss/customerreviews/page={}/id=7/sortby=mostrecent/json"
    service.answers[feed.format(1)] = (200, {"feed": {"entry": [entry(n) for n in range(50)]}})
    service.answers[feed.format(2)] = (200, {"feed": {"entry": entry(50)}})
    _, body = await extract(client, "https://apps.apple.com/de/app/x/id7", parser="appstore_reviews", limit=500)
    assert (body["data"]["count"], body["data"]["country"], len(service.asked)) == (51, "de", 2)
    assert body["data"]["reviews"][50] == {"id": "50", "rating": 4, "title": "ok", "text": "fine", "author": "ann", "version": None, "helpful_votes": 0, "updated_at": None}


async def test_appstore_app_missing_from_a_storefront(client, service):
    service.answers["https://itunes.apple.com/lookup"] = (200, {"resultCount": 0, "results": []})
    assert (await extract(client, "https://apps.apple.com/fr/app/x/id7"))[0] == 404
    service.answers["https://itunes.apple.com/fr/rss/customerreviews/"] = (200, {"feed": {}})
    reviews = "https://apps.apple.com/fr/app/x/id7?see-all=reviews"
    assert (await extract(client, reviews))[0] == 404
    service.answers["https://itunes.apple.com/lookup"] = (200, {"results": [{"trackId": 7}]})
    assert (await extract(client, reviews))[1]["data"]["count"] == 0


def test_play_page_fields_and_changed_page():
    ld = {
        "@type": "SoftwareApplication",
        "name": "Notes",
        "image": "https://play-lh.example/icon",
        "author": {"name": "Ann"},
        "offers": [{"price": "2.99", "priceCurrency": "EUR"}],
        "aggregateRating": {"ratingValue": "4.5123", "ratingCount": "1200"},
    }
    html = f"""<html><body><script type="application/ld+json">{json.dumps(ld)}</script>
    <div><div>1M+</div><div>Downloads</div></div><div><div>Updated on</div><div>Dec 1, 2026</div></div><div><span>Contains ads</span></div>
    <img itemprop="image" src="https://play-lh.example/icon=w240"><img itemprop="image" src="https://play-lh.example/shot=w526"></body></html>"""
    app = read_play_app(html, {"id": "org.notes", "hl": "en", "gl": "de"})
    assert (app["price"], app["currency"], app["rating"], app["rating_count"]) == (2.99, "EUR", 4.512, 1200)
    assert (app["downloads"], app["updated_at"], app["contains_ads"], app["in_app_purchases"]) == ("1M+", "Dec 1, 2026", True, False)
    assert app["screenshots"] == ["https://play-lh.example/shot=w526"]
    with pytest.raises(Exception, match="expected app data"):
        read_play_app("<html><body>consent</body></html>", {"id": "x", "hl": "en", "gl": "us"})


async def test_hackernews_comments_fill_level_by_level_and_skip_deleted(client, service):
    def node(number, *children, author="ann"):
        return {"id": number, "author": author, "text": f"<p>c{number}</p>", "children": list(children)}

    service.answers["https://hn.algolia.com/api/v1/items/1"] = (200, {"id": 1, "title": "T", "children": [node(2, node(5)), node(3, author=None), node(4)]})
    _, body = await extract(client, "https://news.ycombinator.com/item?id=1", limit=2)
    assert [(c["id"], c["text"], c["replies"]) for c in body["data"]["comments"]] == [(2, "c2", []), (4, "c4", [])]


async def test_hackernews_list_leaves_out_dead_items(client, service):
    base = "https://hacker-news.firebaseio.com/v0"
    service.answers[f"{base}/topstories.json"] = (200, [1, 2, 3])
    service.answers[f"{base}/item/1.json"] = (200, {"id": 1, "title": "A", "time": 1700000000})
    service.answers[f"{base}/item/2.json"] = (200, {"id": 2, "dead": True})
    _, body = await extract(client, "https://news.ycombinator.com/")
    assert [(i["rank"], i["id"], i["created_at"]) for i in body["data"]["items"]] == [(1, 1, "2023-11-14T22:13:20Z")]
    del service.answers[f"{base}/item/1.json"]
    assert (await extract(client, "https://news.ycombinator.com/"))[0] == 502


async def test_hackernews_later_pages(client, service):
    base = "https://hacker-news.firebaseio.com/v0"
    service.answers[f"{base}/newstories.json"] = (200, list(range(1, 41)))
    service.answers[f"{base}/item/31.json"] = (200, {"id": 31})
    _, body = await extract(client, "https://news.ycombinator.com/newest?p=2", limit=1)
    assert [(i["rank"], i["id"]) for i in body["data"]["items"]] == [(31, 31)]
    assert (await extract(client, "https://news.ycombinator.com/newest?p=9"))[1]["data"]["items"] == []


async def test_wikipedia_sections_and_missing_article(client, service):
    page = {"pageid": 9, "title": "Köln", "extract": "Lead.\n\n== History ==\nOld.\n=== Roman ===\nOlder.", "coordinates": [{"lat": 50.9, "lon": 6.9}]}
    service.answers["https://de.wikipedia.org/w/api.php"] = (200, {"query": {"pages": [page]}})
    _, body = await extract(client, "https://de.wikipedia.org/wiki/K%C3%B6ln")
    assert body["data"]["summary"] == "Lead."
    assert body["data"]["sections"] == [{"title": "History", "level": 2, "text": "Old."}, {"title": "Roman", "level": 3, "text": "Older."}]
    assert parse_qs(urlsplit(service.asked[0]).query)["titles"] == ["Köln"]
    service.answers["https://de.wikipedia.org/w/api.php"] = (200, {"query": {"pages": [{"title": "Zz", "missing": True}]}})
    assert (await extract(client, "https://de.wikipedia.org/wiki/Zz"))[0] == 404


async def test_stack_question_with_answers(client, service):
    base = "https://api.stackexchange.com/2.3/questions/5"
    service.answers[base] = (200, {"items": [{"question_id": 5, "title": "a &lt; b", "body": "<p>why</p>", "owner": {"display_name": "O&#39;Neil"}}]})
    service.answers[f"{base}/answers"] = (200, {"items": [{"answer_id": 6, "body": "<p>so</p>", "is_accepted": True}]})
    data = (await extract(client, "https://askubuntu.com/questions/5/x"))[1]["data"]
    assert (data["title"], data["author"], data["body_text"]) == ("a < b", "O'Neil", "why")
    assert (data["answers"][0]["id"], data["answers"][0]["accepted"]) == (6, True)


async def test_stack_throttling_is_a_rate_limit(client, service):
    service.answers["https://api.stackexchange.com/"] = (400, {"error_id": 502, "error_name": "throttle_violation"})
    status, body = await extract(client, "https://askubuntu.com/questions/5/x")
    assert (status, body["code"]) == (429, "rate_limited")
    service.answers["https://api.stackexchange.com/"] = (400, {"error_id": 400, "error_name": "bad_parameter"})
    assert (await extract(client, "https://askubuntu.com/questions/5/x"))[0] == 502


@pytest.mark.parametrize(("full_id", "number", "version"), [("solv-int/9701001v1", "solv-int/9701001", 1), ("2401.00001", "2401.00001", None)])
async def test_arxiv_ids(client, service, full_id, number, version):
    entry = f"<entry><id>http://arxiv.org/abs/{full_id}</id><published>1997-01-01T00:00:00Z</published></entry>"
    service.answers["https://export.arxiv.org/api/query"] = (200, f'<feed xmlns="http://www.w3.org/2005/Atom">{entry}</feed>')
    data = (await extract(client, f"https://arxiv.org/abs/{number}"))[1]["data"]
    assert (data["id"], data["version"]) == (number, version)


async def test_arxiv_paper_missing_and_broken(client, service):
    entry = """<entry><id>http://arxiv.org/abs/2401.00001v3</id><title>Deep
      Things</title><published>2024-01-01T00:00:00Z</published><author><name>Ann Lee</name></author><category term="cs.AI"/></entry>"""
    feed = '<feed xmlns="http://www.w3.org/2005/Atom">{}</feed>'
    api, url = "https://export.arxiv.org/api/query", "https://arxiv.org/abs/2401.00001"
    service.answers[api] = (200, feed.format(entry))
    data = (await extract(client, url))[1]["data"]
    assert (data["id"], data["version"], data["title"], data["authors"], data["categories"]) == ("2401.00001", 3, "Deep Things", ["Ann Lee"], ["cs.AI"])
    service.answers[api] = (200, feed.format(""))
    assert (await extract(client, url))[0] == 404
    service.answers[api] = (200, "Rate exceeded.")
    assert (await extract(client, url))[1]["code"] == "extraction_failed"


async def test_places_are_cached_and_can_be_turned_off(client, service, monkeypatch):
    row = {"osm_type": "way", "osm_id": 5, "lat": "48.8", "lon": "2.2", "boundingbox": ["48", "49", "2", "3"], "extratags": {"website": "https://x.example"}}
    service.answers["https://nominatim.openstreetmap.org/search"] = (200, [row])
    for _ in range(2):
        status, body = await extract(client, "https://www.openstreetmap.org/search?query=Eiffel%20%20Tower")
        assert (status, body["data"]["places"][0]["latitude"], body["data"]["places"][0]["website"]) == (200, 48.8, "https://x.example")
    assert len(service.asked) == 1
    assert "OpenStreetMap" in body["data"]["attribution"]
    monkeypatch.setattr(settings, "nominatim_url", "")
    assert (await extract(client, "https://www.openstreetmap.org/node/1"))[0] == 503


async def test_requests_to_a_paced_host_are_spread_out(monkeypatch):
    monkeypatch.setattr(public_api, "_GAPS", {"slow.example": 0.2})
    started = time.monotonic()
    await asyncio.gather(*(public_api.pace("slow.example") for _ in range(3)))
    assert time.monotonic() - started >= 0.35


def bluesky(author, key="1", text="hi", **extra):
    return {"post": {"uri": f"at://did:plc:a/app.bsky.feed.post/{key}", "author": author, "record": {"text": text}, **extra}}


async def test_bluesky_respects_accounts_that_hide_from_visitors(client, service):
    hidden = {"handle": "shy.example", "labels": [{"val": "!no-unauthenticated"}]}
    api = "https://public.api.bsky.app/xrpc/app.bsky"
    thread = bluesky({"handle": "ann.example"}) | {"replies": [bluesky(hidden, "2"), bluesky({"handle": "bo.example"}, "3"), {"notFound": True}]}
    service.answers[f"{api}.feed.getPostThread"] = (200, {"thread": thread})
    data = (await extract(client, "https://bsky.app/profile/ann.example/post/1"))[1]["data"]
    assert (data["text"], [r["author"]["handle"] for r in data["replies"]]) == ("hi", ["bo.example"])
    service.answers[f"{api}.actor.getProfile"] = (200, hidden)
    assert (await extract(client, "https://bsky.app/profile/shy.example"))[0] == 403
    service.answers[f"{api}.actor.getProfile"] = (400, {"error": "InvalidRequest"})
    assert (await extract(client, "https://bsky.app/profile/gone.example"))[0] == 404


def toot(number, parent=None, **extra):
    return {"id": number, "content": f"<p>post {number}</p>", "account": {"acct": "ann"}, "in_reply_to_id": parent, **extra}


class _Server(LocalHandler):
    pages = {
        "/robots.txt": "User-agent: *\nDisallow: /@private",
        "/api/v1/statuses/1": json.dumps(toot("1", replies_count=2)),
        "/api/v1/statuses/1/context": json.dumps({"descendants": [toot("2", "1"), toot("3", "2"), toot("4", "99")]}),
        "/api/v1/statuses/5": json.dumps(toot("5", content="<p>a <b>b</b></p>" * 300_000)),
        "/api/v1/statuses/7": '{"id": 7, "kind": "something else"}',
        "/api/v1/statuses/8": "x" * 5000,
    }

    def do_GET(self):  # noqa: N802
        body = self.pages.get(self.path, "")
        self.reply(body, 200 if body else 404)


@pytest.fixture
def mastodon(serve):
    return serve(_Server).base


async def test_mastodon_post_over_http(client, mastodon, monkeypatch):
    status, body = await extract(client, f"{mastodon}/@ann/1")
    assert status == 200, body
    replies = body["data"]["replies"]
    assert (body["data"]["text"], [r["id"] for r in replies], [r["id"] for r in replies[0]["replies"]]) == ("post 1", ["2"], ["3"])
    assert (await extract(client, f"{mastodon}/@ann/6"))[0] == 404
    assert "not a Mastodon server" in (await extract(client, f"{mastodon}/@ann/7"))[1]["error"]
    assert (await extract(client, f"{mastodon}/@private/1"))[1]["code"] == "robots_blocked"
    monkeypatch.setattr(http, "_MAX_BYTES", 1000)
    status, body = await extract(client, f"{mastodon}/@ann/8")
    assert (status, body["code"]) == (502, "fetch_failed")


async def test_hostile_post_does_not_hold_up_other_requests(client, mastodon):
    request = asyncio.create_task(extract(client, f"{mastodon}/@ann/5"))
    longest = 0.0
    while not request.done():
        started = time.monotonic()
        await asyncio.sleep(0.01)
        longest = max(longest, time.monotonic() - started)
    assert request.result()[0] == 200
    assert longest < 1.5


async def test_private_addresses_are_refused(client):
    status, body = await extract(client, "http://169.254.169.254/@ann/1")
    assert (status, body["code"]) == (400, "validation_error")


@pytest.mark.parametrize(("upstream", "status", "code"), [(404, 404, "resource_not_found"), (403, 429, "rate_limited"), (500, 502, "extraction_failed")])
async def test_existing_reader_failures_are_told_apart(client, monkeypatch, upstream, status, code):
    async def reader_get(url, **kwargs):
        return SimpleNamespace(status_code=upstream)

    monkeypatch.setattr("pawgrab.engine.github.reader_get", reader_get)
    got, body = await extract(client, "https://github.com/ann/gone")
    assert (got, body["code"]) == (status, code)
