import threading
import zlib

import pytest

from pawgrab.config import settings
from pawgrab.engine import feed, robots, sitemap, webhook
from pawgrab.utils import url_safety
from tests.conftest import LocalHandler


@pytest.fixture
def server(serve):
    """A local server that answers each path with a (content type, body) pair, compressed when the client allows it."""

    class _Handler(LocalHandler):
        def do_GET(self):  # noqa: N802
            self.server.seen.append(self.path)
            content_type, body = self.server.pages.get(self.path, ("text/html", b""))
            self.reply(body, 200 if body else 404, content_type, **({"Content-Encoding": "gzip"} if content_type == "gzip" else {}))

        do_POST = do_GET  # noqa: N815

    found = serve(_Handler)
    found.pages = {}
    robots.clear_cache()
    yield found
    robots.clear_cache()
    found.shutdown()
    found.server_close()


async def test_site_files_are_parsed_off_the_event_loop(server, monkeypatch):
    server.pages = {
        "/robots.txt": ("text/plain", b"User-agent: *\nDisallow: /x\n"),
        "/sitemap.xml": ("text/xml", f"<urlset><url><loc>{server.base}/a</loc></url></urlset>".encode()),
        "/": ("text/html", b"<a href=/b>b</a>"),
        "/feed": ("text/xml", b"<rss><channel><item><title>t</title></item></channel></rss>"),
    }
    threads = {}

    def spy(module, name):
        parse = getattr(module, name)

        def noted(*args):
            threads[name] = threading.current_thread()
            return parse(*args)

        monkeypatch.setattr(module, name, noted)

    for module, name in ((robots, "_parse"), (sitemap, "_parse_sitemap"), (sitemap, "_page_links"), (feed, "_read_feed")):
        spy(module, name)
    found, _ = await sitemap.discover_urls(server.base, sitemap="include")
    assert sorted(url.removeprefix(server.base) for url in found) == ["/a", "/b"]
    assert (await feed.fetch_feed(f"{server.base}/feed"))["count"] == 1
    assert len(threads) == 4 and threading.current_thread() not in threads.values()


async def test_only_the_start_of_a_huge_robots_file_is_read(server):
    rules = "User-agent: *\nDisallow: /early\n" + "# filler\n" * 80_000 + "Disallow: /late\n"
    server.pages["/robots.txt"] = ("text/plain", rules.encode())
    assert not await robots.is_allowed(f"{server.base}/early") and await robots.is_allowed(f"{server.base}/late")


async def test_compressed_bodies_are_cut_off_at_the_size_limit(server):
    packer = zlib.compressobj(9, zlib.DEFLATED, 31)
    server.pages["/bomb"] = ("gzip", b"".join(packer.compress(bytes(1_000_000)) for _ in range(40)) + packer.flush())
    with pytest.raises(Exception, match="max file size"):
        await feed.fetch_feed(f"{server.base}/bomb")
    attempt = await webhook._attempt(f"{server.base}/bomb", {}, "", "id")
    assert attempt["accepted"] is False and attempt["error"]


@pytest.mark.parametrize("host", ["rebind.localhost", "rebind.localhost."])
async def test_webhook_goes_to_the_address_that_was_checked(server, monkeypatch, host):
    async def resolve(name):
        return ["93.184.216.34"]

    monkeypatch.setattr(settings, "allow_private_urls", False)
    monkeypatch.setattr(settings, "webhook_timeout", 1)
    monkeypatch.setattr(url_safety, "_resolve", resolve)
    monkeypatch.setattr(url_safety, "_BLOCKED_SUFFIXES", (".internal",))
    assert not (await webhook._attempt(f"http://{host}:{server.server_port}/admin", {}, "", "id"))["accepted"]
    assert server.seen == []
