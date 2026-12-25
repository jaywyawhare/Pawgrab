import asyncio
import base64
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import Response
from typer.testing import CliRunner

from pawgrab.cli.main import app
from pawgrab.config import settings
from pawgrab.engine import live_session
from pawgrab.main import create_app
from pawgrab.mcp import client
from pawgrab.models.agent import AgentResponse
from pawgrab.models.answer import AnswerCitation, AnswerResponse
from pawgrab.models.brand import BrandResponse, StyleguideResponse
from pawgrab.models.map import MapResponse
from pawgrab.models.papers import PaperResponse, RelatedPapersResponse
from pawgrab.models.product import Product, ProductResponse
from pawgrab.models.scrape import ScrapeResponse
from pawgrab.models.search import SearchResponse
from pawgrab.models.sites import SiteResponse
from pawgrab.queue import manager
from pawgrab.queue.records import append_errors, error_entry
from tests.test_browser_sessions import StatefulPool
from tests.test_monitors import pool, redis  # noqa: F401

runner = CliRunner()


def _invoke(handler, response, *args):
    """Run a command with the API handler behind it replaced, returning the result and what the handler got."""
    with patch(f"pawgrab.api.{handler}", new_callable=AsyncMock, return_value=response) as called:
        return runner.invoke(app, list(args)), called.call_args


class TestScrapeCommand:
    def _run(self, *args, response=None, error=None):
        response = response or ScrapeResponse(success=True, url="https://example.com", markdown="Hello world", text="plain", json_data=[{"a": 1}], csv_data="a,b", xml_data="<a/>")
        with patch("pawgrab.engine.scrape_service.scrape_url", new_callable=AsyncMock, return_value=response, side_effect=error) as scrape:
            return runner.invoke(app, ["scrape", "https://example.com", *args]), scrape

    def test_success(self):
        result, scrape = self._run()
        assert (result.exit_code, result.stdout) == (0, "Hello world\n")
        assert scrape.call_args.kwargs["wait_for_js"] is None

    def test_output_is_printed_unchanged(self):
        """Long lines must not be wrapped, nor :emoji: codes or [markup] rewritten."""

        text = "word " * 60 + "https://example.com/" + "x" * 200 + " :smile: [red]not markup[/red]"
        result, _ = self._run(response=ScrapeResponse(success=True, url="u", markdown=text))
        assert result.stdout == text + "\n"

    def test_every_format(self):
        for name, expected in {"text": "plain", "csv": "a,b", "xml": "<a/>"}.items():
            assert self._run("--format", name)[0].stdout.strip() == expected
        assert '"a": 1' in self._run("--format", "json")[0].stdout
        assert self._run("--format", "nope")[0].exit_code == 2

    def test_js_can_be_skipped(self):
        assert self._run("--no-js")[1].call_args.kwargs["wait_for_js"] is False
        assert self._run("--js")[1].call_args.kwargs["wait_for_js"] is True

    def test_plain_scrapes_ask_for_no_page_outputs(self):
        assert self._run()[1].call_args.kwargs["outputs"] is None

    def test_page_outputs_are_printed_as_json(self):
        page = ScrapeResponse(success=True, url="https://e.com", markdown="# Hi", emails=["a@e.com"], parsed={"title": "Hi", "next": None})
        rules = ("--rules", '{"title": "h1", "next": "a.next@href"}')
        result, scrape = self._run("--emails", *rules, response=page)
        assert json.loads(result.stdout) == {"url": "https://e.com", "emails": ["a@e.com"], "parsed": {"title": "Hi", "next": None}}
        outputs = scrape.call_args.kwargs["outputs"]
        assert outputs.emails and outputs.parse_rules["next"].attribute == "href"
        assert json.loads(self._run("--emails", "-f", "markdown", response=page)[0].stdout)["markdown"] == "# Hi"

    def test_links_can_be_dropped_from_markdown(self):
        result, scrape = self._run("--drop-links", "--drop-images")
        assert result.stdout == "Hello world\n"
        assert (scrape.call_args.kwargs["outputs"].include_links, scrape.call_args.kwargs["outputs"].include_images) == (False, False)

    def test_rules_come_from_a_file_and_bad_ones_are_usage_errors(self, tmp_path):
        rules = tmp_path / "rules.json"
        rules.write_text('{"t": "h1"}')
        assert self._run("--rules", f"@{rules}")[1].call_args.kwargs["outputs"].parse_rules["t"].selector == "h1"
        for bad in ("{", "[1]", "@/no/such/file", '{"t": "h1["}'):
            result, scrape = self._run("--rules", bad)
            assert (result.exit_code, scrape.called) == (2, False)

    def test_failures_exit_1_and_keep_stdout_clean(self):
        for kwargs in ({"error": Exception("Connection refused")}, {"response": ScrapeResponse(success=False, url="u", error="Connection refused")}):
            result, _ = self._run(**kwargs)
            assert (result.exit_code, result.stdout) == (1, "")
            assert "Connection refused" in result.stderr


class TestScrapeRenderOptions:
    page = ScrapeResponse(success=True, url="u", markdown="Hi", screenshot_base64=base64.b64encode(b"IMG").decode(), pdf_base64=base64.b64encode(b"PDF").decode())

    def _run(self, *args, response=page, browser=True):
        with (
            patch("pawgrab.dependencies.try_browser_pool", new_callable=AsyncMock, return_value=object() if browser else None),
            patch("pawgrab.engine.scrape_service.scrape_url", new_callable=AsyncMock, return_value=response) as scrape,
        ):
            return runner.invoke(app, ["scrape", "https://a.com", *args]), scrape

    def test_captures_are_saved_next_to_the_content(self, tmp_path):
        image, pdf = tmp_path / "a.webp", tmp_path / "a.pdf"
        result, scrape = self._run("--screenshot", str(image), "--quality", "60", "--screenshot-selector", "#x", "--pdf", str(pdf), "--paper", "A4", "--landscape")
        assert (result.exit_code, result.stdout) == (0, "Hi\n")
        assert (image.read_bytes(), pdf.read_bytes()) == (b"IMG", b"PDF")
        sent = scrape.call_args.kwargs
        assert sent["screenshot"] and sent["pdf"]
        shot, paper = sent["render"].screenshot_options, sent["render"].pdf_options
        assert (shot.format, shot.quality, shot.selector, paper.format, paper.landscape) == ("webp", 60, "#x", "A4", True)

    def test_browser_and_file_options_reach_the_pipeline(self):
        args = ["--viewport", "1280x800", "--color-scheme", "dark", "--wait-until", "load", "--wait-for", "#x", "--block-popups", "--block-ads"]
        sent = self._run(*args, "--profile", "shop", "--pages", "2-3", "--ocr", "off")[1].call_args.kwargs
        render = sent["render"]
        assert (render.viewport.width, render.viewport.height, render.color_scheme, render.wait_until) == (1280, 800, "dark", "load")
        assert (render.wait_for_selector, render.block_popups, render.block_ads) == ("#x", True, True)
        assert (sent["profile"], sent["document"]["pages"], sent["document"]["ocr"]) == ("shop", "2-3", "off")

    def test_network_responses_are_printed(self):
        page = ScrapeResponse(success=True, url="u", network_responses=[{"url": "https://a.com/api"}])
        assert json.loads(self._run("--network-url", "*/api*", response=page)[0].stdout) == {"url": "u", "network_responses": [{"url": "https://a.com/api"}]}

    def test_options_that_do_not_fit_together_are_usage_errors(self):
        for args in (
            ["--viewport", "wide"],
            ["--viewport", "10x10"],
            ["--mobile", "--viewport", "400x800"],
            ["--mobile", "--no-js"],
            ["--screenshot", "a.png", "--no-js"],
            ["--screenshot", "a.gif"],
            ["--screenshot", "a.png", "--quality", "5"],
            ["--quality", "5"],
            ["--paper", "A4"],
            ["--pages", "5-1"],
        ):
            result, scrape = self._run(*args)
            assert (result.exit_code, scrape.called) == (2, False), args

    def test_missing_browser_or_capture_exits_1(self, tmp_path):
        result, scrape = self._run("--mobile", browser=False)
        assert (result.exit_code, scrape.called) == (1, False)
        assert "none could be started" in result.stderr
        empty = ScrapeResponse(success=True, url="u", markdown="Hi", warnings=["Screenshot failed: TimeoutError"])
        result, _ = self._run("--screenshot", str(tmp_path / "a.png"), response=empty)
        assert (result.exit_code, list(tmp_path.iterdir())) == (1, [])
        assert "Screenshot failed" in result.stderr and "no screenshot" in result.stderr


class TestFileCommands:
    def test_parse_reads_a_document(self, tmp_path):
        table = tmp_path / "t.csv"
        table.write_text("name,price\nShoe,5\n")
        assert "| Shoe | 5 |" in runner.invoke(app, ["parse", str(table)]).stdout
        body = json.loads(runner.invoke(app, ["parse", str(table), "--json"]).stdout)
        assert (body["document"]["format"], body["document"]["filename"]) == ("csv", "t.csv")
        assert "Shoe" in runner.invoke(app, ["parse", "-", "-f", "text"], input=table.read_bytes()).stdout

    def test_parse_errors(self, tmp_path):
        broken = tmp_path / "x.pdf"
        broken.write_bytes(b"%PDF-1.7 broken")
        result = runner.invoke(app, ["parse", str(broken)])
        assert (result.exit_code, result.stdout) == (1, "") and "Error" in result.stderr
        assert runner.invoke(app, ["parse", str(tmp_path / "none.pdf")]).exit_code == 2
        assert runner.invoke(app, ["parse", str(broken), "--pages", "x"]).exit_code == 2

    def test_formats(self):
        assert "docx" in runner.invoke(app, ["formats"]).stdout
        assert json.loads(runner.invoke(app, ["formats", "--json"]).stdout)["max_pages"] == settings.document_max_pages


class TestMapCommand:
    def test_urls_are_printed_one_per_line(self):
        response = MapResponse(success=True, url="u", urls=["https://a.com/1", "https://a.com/2"])
        args = ["--sitemap", "only", "--exclude-path", "^/tag/", "--ignore-query", "-n", "5"]
        result, call = _invoke("map.map_site", response, "map", "https://a.com", *args)
        assert result.stdout == "https://a.com/1\nhttps://a.com/2\n"
        request = call.args[0]
        assert (request.sitemap, request.exclude_path_patterns, request.ignore_query_parameters, request.limit) == ("only", ["^/tag/"], True, 5)
        assert json.loads(_invoke("map.map_site", response, "map", "https://a.com", "--details")[0].stdout)["urls"][0] == "https://a.com/1"
        assert _invoke("map.map_site", response, "map", "https://a.com", "--include-path", "(")[0].exit_code == 2


class TestAgentCommand:
    def test_limits_reach_the_agent(self):
        with patch("pawgrab.ai.agent.run_agent", new_callable=AsyncMock, return_value=AgentResponse(success=True)) as run:
            args = ["--url", "https://a.com", "--only-urls", "--schema", '{"type": "object"}', "--max-tokens", "5000", "--max-seconds", "60", "--allowed-domain", "a.com"]
            assert runner.invoke(app, ["agent", "goal", *args]).exit_code == 0
        sent = run.call_args.kwargs
        assert (sent["urls"], sent["only_urls"], sent["json_schema"]) == (["https://a.com/"], True, {"type": "object"})
        assert (sent["max_tokens"], sent["max_seconds"], sent["allowed_domains"], sent["effort"]) == (5000, 60, ["a.com"], settings.agent_default_effort)
        assert runner.invoke(app, ["agent", "goal", "--only-urls"]).exit_code == 2

    def test_success(self):
        resp = AgentResponse(success=True, data={"title": "Test"}, sources=["https://example.com"])
        with patch("pawgrab.ai.agent.run_agent", new_callable=AsyncMock, return_value=resp):
            result = runner.invoke(app, ["agent", "find the title", "--url", "https://example.com"])

        assert result.exit_code == 0
        assert "title" in result.output

    def test_missing_prompt_fails(self):
        assert runner.invoke(app, ["agent"]).exit_code != 0

    def test_error_exits_1(self):
        with patch("pawgrab.ai.agent.run_agent", new_callable=AsyncMock, side_effect=Exception("LLM failed")):
            result = runner.invoke(app, ["agent", "goal"])

        assert result.exit_code == 1


class TestSearchCommand:
    def test_options_reach_the_request(self):
        args = ["--also", "b", "-v", "developer", "--type", "repos", "--type", "docs", "-n", "3", "--include-domain", "a.com", "--highlights"]
        result, call = _invoke("search.search", SearchResponse(success=True, query="a", search_results=[{"title": "T"}]), "search", "a", *args)
        request = call.args[0]
        assert json.loads(result.stdout)["search_results"] == [{"title": "T"}]
        assert (request.queries, request.vertical, request.developer_types, request.num_results) == (["b"], "developer", ["repos", "docs"], 3)
        assert (request.include_domains, request.highlights, request.scrape) == (["a.com"], True, False)

    def test_options_that_do_not_fit_together_are_usage_errors(self):
        for args in (["--sort", "date"], ["--from", "2026-01-01"], ["-v", "news", "--from", "yesterday"], ["-v", "shops"], ["-n", "11"]):
            assert _invoke("search.search", None, "search", "a", *args)[0].exit_code == 2

    def test_provider_failure_exits_1(self):
        with patch("pawgrab.api.search.vertical_search", new_callable=AsyncMock, side_effect=RuntimeError("down")):
            result = runner.invoke(app, ["search", "a", "-v", "news"])
        assert (result.exit_code, result.stdout) == (1, "")
        assert "Search provider error" in result.stderr


class TestAnswerCommand:
    response = AnswerResponse(
        success=True, question="q", answer="Yes. [1]", citations=[AnswerCitation(number=1, url="https://a.com", title="A", passage="p")], unsupported=["Maybe."]
    )

    def test_prints_the_answer_and_its_citations(self):
        result, _ = _invoke("answer.answer", self.response, "answer", "q")
        assert result.stdout == "Yes. [1]\n\n[1] A - https://a.com\n"
        assert "Not backed by a source: Maybe." in result.stderr

    def test_json_and_schema_print_the_whole_response(self):
        assert json.loads(_invoke("answer.answer", self.response, "answer", "q", "--json")[0].stdout)["unsupported"] == ["Maybe."]
        result, call = _invoke("answer.answer", self.response, "answer", "q", "--schema", '{"type": "object"}', "-d", "deep")
        assert json.loads(result.stdout)["question"] == "q"
        assert (call.args[0].json_schema, call.args[0].depth) == ({"type": "object"}, "deep")

    def test_unanswered_question_exits_1(self):
        result, _ = _invoke("answer.answer", AnswerResponse(success=False, question="q", error="no sources"), "answer", "q")
        assert result.exit_code == 1
        assert "no sources" in result.stderr

    def test_missing_provider_is_explained(self, monkeypatch):
        for name in ("openai_api_key", "openai_base_url"):
            monkeypatch.setattr(settings, name, "")
        result = runner.invoke(app, ["answer", "q"])
        assert (result.exit_code, result.stdout) == (1, "")
        assert "LLM provider unavailable" in result.stderr


class TestSiteCommands:
    def test_paper_and_its_relations(self):
        result, call = _invoke("papers.read_paper", PaperResponse(paper={"title": "T"}), "paper", "pmid:1", "-q", "x")
        assert json.loads(result.stdout)["paper"] == {"title": "T"}
        assert call.args == ("pmid:1", "x", 5)
        _, call = _invoke("papers.related", RelatedPapersResponse(paper_id="p", mode="citations"), "paper", "pmid:1", "-r", "citations")
        assert call.args == ("pmid:1", "citations", None, 10)
        assert _invoke("papers.read_paper", None, "paper", "pmid:1", "-n", "21")[0].exit_code == 2
        assert "Unrecognized paper id" in runner.invoke(app, ["paper", "nope"]).stderr

    def test_brand_accepts_a_domain_page_or_email(self):
        response = BrandResponse(domain="acme.com", url="https://acme.com/", method="css")
        for target, field in (("acme.com", "domain"), ("https://acme.com/about", "url"), ("sam@acme.com", "email")):
            result, call = _invoke("brand.brand", response, "brand", target, "--fresh")
            assert json.loads(result.stdout)["domain"] == "acme.com"
            assert (str(getattr(call.args[0], field)), call.args[0].cache_ttl) == (target, 0)
        assert "work email address" in _invoke("brand.brand", None, "brand", "sam@gmail.com")[0].stderr

    def test_styleguide(self):
        result, call = _invoke("brand.styleguide", StyleguideResponse(domain="a.com", url="https://a.com/", method="css"), "styleguide", "a.com")
        assert json.loads(result.stdout)["method"] == "css"
        assert (call.args[0].domain, call.args[0].cache_ttl) == ("a.com", None)
        assert _invoke("brand.styleguide", None, "styleguide", "sam@a.com")[0].exit_code == 2

    def test_logo_is_written_to_a_file_or_stdout(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        image = Response(content=b"\x89PNG", media_type="image/png")
        result, call = _invoke("brand.logo", image, "logo", "https://A.com/x", "-b", "dark", "--type", "icon")
        assert (tmp_path / "a.com.png").read_bytes() == b"\x89PNG"
        assert (result.stdout, result.stderr) == ("", "Wrote a.com.png\n")
        assert call.args == ("https://A.com/x", "icon", "dark")
        assert _invoke("brand.logo", image, "logo", "a.com", "-o", "-")[0].stdout_bytes == b"\x89PNG"
        assert _invoke("brand.logo", Response(b"<svg/>", media_type="image/svg+xml"), "logo", "a.com")[0].stderr == "Wrote a.com.svg\n"

    def test_product(self):
        response = ProductResponse(success=True, url="https://a.com/p", is_product_page=True, product=Product(name="Shoe", price=5))
        result, call = _invoke("product.product", response, "product", "https://a.com/p", "--language", "de-DE")
        assert json.loads(result.stdout)["product"]["price"] == 5
        assert call.args[0].headers == {"Accept-Language": "de-DE"}

    def test_site_and_the_list_of_sites(self):
        response = SiteResponse(success=True, url="u", parser="pypi_package", data={"name": "x"})
        result, call = _invoke("sites.extract_site", response, "site", "https://pypi.org/project/x/", "-n", "3")
        assert json.loads(result.stdout)["data"] == {"name": "x"}
        assert call.args[0].limit == 3
        assert "No parser handles this URL" in runner.invoke(app, ["site", "https://example.com/"]).stderr
        assert "pypi_package" in {parser["name"] for parser in json.loads(runner.invoke(app, ["sites", "--json"]).stdout)["parsers"]}
        assert "pypi" in runner.invoke(app, ["sites"]).stdout


@pytest.fixture
def api(redis, pool, monkeypatch):  # noqa: F811
    """The real API, reached by the commands over HTTP with an API key."""
    real = httpx.AsyncClient
    monkeypatch.setattr(settings, "api_key", "k1")
    server = create_app()
    monkeypatch.setattr(client.httpx, "AsyncClient", lambda **kwargs: real(transport=httpx.ASGITransport(app=server), **kwargs))


class TestMonitorCommands:
    def _json(self, *args):
        result = runner.invoke(app, ["monitors", *args])
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    def test_life_of_a_monitor(self, api):
        made = self._json("create", "https://a.com/pricing", "-s", "#price", "--ignore", "Updated .*", "--cron", "0 9 * * *", "--timezone", "Asia/Kolkata", "--goal", "g")
        id = made["monitor_id"]
        assert (made["name"], made["target"]["include_selectors"], made["schedule"]["timezone"]) == ("https://a.com/pricing", ["#price"], "Asia/Kolkata")
        listing = runner.invoke(app, ["monitors", "list"]).stdout
        assert id in listing and "active" in listing
        assert self._json("list", "--type", "search", "--json")["total"] == 0
        assert self._json("run", id)["run_id"] == made["active_run_id"]
        assert self._json("runs", id)["total"] == 1
        updated = self._json("update", id, "--name", "N", "--every", "60", "--goal", "")
        assert (updated["name"], updated["goal"], updated["schedule"]["interval_minutes"]) == ("N", None, 60)
        assert self._json("pause", id)["status"] == "paused"
        assert self._json("resume", id)["status"] == "active"
        assert self._json("show", id, "--snapshot")["snapshot"] is None
        assert "No changes so far" in runner.invoke(app, ["monitors", "changes", id]).stderr
        assert "deleted" in runner.invoke(app, ["monitors", "delete", id]).stdout
        gone = runner.invoke(app, ["monitors", "show", id])
        assert (gone.exit_code, gone.stdout) == (1, "")
        assert "Monitor not found" in gone.stderr

    def test_every_target_type_can_be_created(self, api):
        schema = '{"type": "object", "properties": {"price": {"type": "number"}}}'
        assert self._json("create", "https://a.com", "-t", "sitemap", "--include-path", "^/blog/")["target"]["include_path_patterns"] == ["^/blog/"]
        assert self._json("create", "https://a.com", "-t", "extract", "--schema", schema)["target"]["json_schema"] == json.loads(schema)
        assert self._json("create", "scraping", "-t", "search", "--results", "3", "--time-range", "week")["target"]["num_results"] == 3

    def test_wrong_options_are_usage_errors(self, api):
        for args in (["-t", "sitemap", "--results", "3"], ["-t", "extract"], ["--every", "5", "--cron", "0 9 * * *"], ["--cron", "nope"], ["--timezone", "UTC"]):
            assert runner.invoke(app, ["monitors", "create", "https://a.com", *args]).exit_code == 2
        assert runner.invoke(app, ["monitors", "update", "abc"]).exit_code == 2

    def test_wrong_key_is_explained(self, api, monkeypatch):
        monkeypatch.setattr(client, "auth_headers", lambda: {"Authorization": "Bearer other"})
        assert "Invalid or missing API key" in runner.invoke(app, ["monitors", "list"]).stderr

    def test_unreachable_api_is_explained(self, monkeypatch):
        monkeypatch.setattr(settings, "mcp_api_url", "http://localhost:8000")
        result = runner.invoke(app, ["monitors", "--api-url", "http://127.0.0.1:1", "list"])
        assert result.exit_code == 1
        assert "request to Pawgrab API failed" in result.stderr

    def test_changes_are_readable(self, monkeypatch):
        empty = {"detected_at": 0, "summary": "s", "fields": [], "added_urls": [], "removed_urls": [], "new_results": [], "diff": None}
        changes = [
            {**empty, "diff": "-24 [a]\n+31 [b]"},
            {**empty, "fields": [{"path": "$.price", "change": "modified", "old": 24, "new": None}]},
            {**empty, "added_urls": ["https://a.com/new"], "removed_urls": ["https://a.com/old"]},
            {**empty, "new_results": [{"url": "https://b.com", "title": "B"}]},
        ]
        answer = httpx.Response(200, json={"changes": changes, "total": 9, "page": 1, "has_next": True})
        monkeypatch.setattr(client, "send", AsyncMock(return_value=answer))
        result = runner.invoke(app, ["monitors", "changes", "abc"])
        for line in ("-24 [a]", "+31 [b]", "  $.price: 24 -> null", "  + https://a.com/new", "  - https://a.com/old", "  + https://b.com"):
            assert line in result.stdout.splitlines()
        assert "--page 2" in result.stderr


def _api_json(*args):
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


@pytest.fixture
def jobs(api, monkeypatch):
    """Jobs the API put on the queue, as (name, id, arguments)."""
    queued = []

    async def _enqueue(name, job_id, *args, **kwargs):
        queued.append((name, job_id, args, kwargs))

    for module in ("crawl", "batch", "agent_jobs"):
        monkeypatch.setattr(f"pawgrab.api.{module}.get_arq_pool", AsyncMock(return_value=AsyncMock(enqueue_job=_enqueue)))
    return queued


class TestJobCommands:
    def _finish(self, kind, job_id, **fields):
        asyncio.run(manager.update_job(kind, job_id, status="completed", **fields))

    def test_life_of_a_crawl(self, jobs, redis, tmp_path):  # noqa: F811
        args = ["-n", "5", "-d", "2", "-f", "html", "--include-path", "^/docs/", "--sitemap", "include", "--ignore-query", "--delay", "0.5", "--max-duration", "60"]
        id = _api_json("crawl", "start", "https://a.com", *args, "--scrape-options", '{"links": true, "mobile": true}')["job_id"]
        name, queued_id, sent, _ = jobs.pop()
        assert (name, queued_id, sent[:3]) == ("crawl_job", id, ("https://a.com/", 5, 2))
        options = json.loads(redis.data[f"pawgrab:crawl:{id}"]["options"])
        assert options["scrape_options"] == {"links": True, "mobile": True}
        assert (options["sitemap"], options["ignore_query_parameters"], options["delay"], options["max_duration"]) == ("include", True, 0.5, 60)
        listing = runner.invoke(app, ["crawl", "list", "--active"]).stdout
        assert id in listing and "https://a.com" in listing

        asyncio.run(manager.append_result("crawl", id, ScrapeResponse(success=True, url="https://a.com/", markdown="Hi").model_dump()))
        asyncio.run(append_errors("crawl", id, error_entry("https://a.com/x", PermissionError("robots"))))
        self._finish("crawl", id)
        status = _api_json("crawl", "status", id)
        assert (status["status"], status["error_count"], "results" in status) == ("completed", 1, False)
        assert _api_json("crawl", "results", id)["results"][0]["markdown"] == "Hi"
        assert "https://a.com/x  " in runner.invoke(app, ["crawl", "errors", id]).stdout
        assert _api_json("crawl", "errors", id, "--json")["total"] == 1
        out = tmp_path / "pages.ndjson"
        result = runner.invoke(app, ["crawl", "download", id, "-o", str(out)])
        assert (result.exit_code, result.stdout) == (0, "")
        assert json.loads(out.read_text())["markdown"] == "Hi"
        assert json.loads(runner.invoke(app, ["crawl", "download", id]).stdout)["markdown"] == "Hi"
        assert id in runner.invoke(app, ["crawl", "list"]).stdout
        assert runner.invoke(app, ["crawl", "cancel", id]).exit_code == 1

    def test_batch_from_arguments_and_a_file(self, jobs, tmp_path):
        urls = tmp_path / "urls.txt"
        urls.write_text("https://b.com\n\nnot a url\n")
        started = _api_json("batch", "start", "https://a.com", "--file", str(urls), "--skip-invalid", "--no-js", "--concurrency", "2")
        assert (started["total_urls"], started["invalid_urls"][0]["url"]) == (2, "not a url")
        assert _api_json("batch", "errors", started["job_id"], "--json")["errors"][0]["url"] == "not a url"
        assert _api_json("batch", "cancel", started["job_id"])["status"] == "cancelling"
        assert _api_json("batch", "start", "--file", "-", "https://a.com")["total_urls"] == 1
        refused = runner.invoke(app, ["batch", "start", "nope"])
        assert (refused.exit_code, refused.stdout) == (1, "") and "urls" in refused.stderr
        assert runner.invoke(app, ["batch", "start"]).exit_code == 2
        assert runner.invoke(app, ["batch", "start", "--file", str(tmp_path / "none")]).exit_code == 2

    def test_wait_prints_the_finished_job(self, jobs, monkeypatch):
        monkeypatch.setattr("pawgrab.cli.remote.time.sleep", lambda _: self._finish("batch", jobs[-1][1]))
        result = runner.invoke(app, ["batch", "start", "https://a.com", "--wait"])
        assert (result.exit_code, json.loads(result.stdout)["status"]) == (0, "completed")
        monkeypatch.setattr("pawgrab.cli.remote.time.sleep", lambda _: asyncio.run(manager.update_job("crawl", jobs[-1][1], status="failed", error="boom")))
        result = runner.invoke(app, ["crawl", "start", "https://a.com", "--wait"])
        assert (result.exit_code, json.loads(result.stdout)["error"]) == (1, "boom")

    def test_agent_job(self, jobs):
        id = _api_json("agent-jobs", "start", "find it", "--url", "https://a.com", "--only-urls", "--max-seconds", "60", "-e", "high", "--schema", '{"type": "object"}')["job_id"]
        sent = json.loads(jobs.pop()[2][0])
        assert (sent["only_urls"], sent["max_seconds"], sent["effort"], sent["schema"]) == (True, 60, "high", {"type": "object"})
        asyncio.run(manager.append_result("agent", id, {"action": "fetch", "url": "https://a.com", "elapsed_ms": 1500, "reason": "start", "ok": False}))
        assert runner.invoke(app, ["agent-jobs", "trace", id]).stdout == "1.5s  fetch (failed)  https://a.com  start\n"
        assert _api_json("agent-jobs", "show", id)["steps_taken"] == 1
        listing = runner.invoke(app, ["agent-jobs", "list"]).stdout
        assert id in listing and "find it" in listing
        assert _api_json("agent-jobs", "cancel", id)["status"] == "cancelling"

    def test_unknown_jobs_and_bad_options_are_explained(self, jobs, tmp_path):
        for command in (["crawl", "status"], ["batch", "errors"], ["agent-jobs", "show"], ["crawl", "download", "-o", str(tmp_path / "x")]):
            result = runner.invoke(app, [*command, "a" * 12])
            assert (result.exit_code, result.stdout) == (1, "") and "not found" in result.stderr
        assert not (tmp_path / "x").exists()
        assert "unterminated subpattern" in runner.invoke(app, ["crawl", "start", "https://a.com", "--include-path", "("]).stderr
        assert runner.invoke(app, ["crawl", "start", "https://a.com", "--scrape-options", "["]).exit_code == 2


class TestBrowserCommands:
    def test_session_and_its_profile(self, api, monkeypatch, tmp_path):
        monkeypatch.setattr("pawgrab.engine.robots.is_allowed", AsyncMock(return_value=True))
        monkeypatch.setattr(live_session, "_LIVE", {})
        browser = StatefulPool()
        for module in ("browser_sessions", "interact"):
            monkeypatch.setattr(f"pawgrab.api.{module}.try_browser_pool", AsyncMock(return_value=browser))
        id = _api_json("sessions", "open", "https://example.com/", "--profile", "shop", "--save-profile")["id"]
        page = _api_json("sessions", "act", id, '[{"type": "wait", "amount": 1}]', "--url", "https://example.com/a")
        assert page["current_url"] == "https://example.com/a"
        assert id in runner.invoke(app, ["sessions", "list"]).stdout
        assert _api_json("sessions", "show", id)["profile"] == "shop"
        image = tmp_path / "s.png"
        assert runner.invoke(app, ["sessions", "screenshot", id, "-o", str(image)]).exit_code == 0
        assert image.read_bytes().startswith(b"\x89PNG")
        assert _api_json("sessions", "close", id)["profile_saved"] is True
        assert runner.invoke(app, ["sessions", "show", id]).exit_code == 1
        for args in (["[]", "--prompt", "x"], ["{}"]):
            assert runner.invoke(app, ["sessions", "act", id, *args]).exit_code == 2
        assert _api_json("profiles", "show", "shop")["cookie_count"] == 1

    def test_profiles_are_saved_listed_and_deleted(self, api, tmp_path):
        state = tmp_path / "state.json"
        state.write_text('{"cookies": [{"name": "sid", "value": "S3CRET", "domain": "example.com"}]}')
        saved = runner.invoke(app, ["profiles", "save", "shop", f"@{state}", "--description", "Mine"])
        assert (saved.exit_code, "S3CRET" in saved.output) == (0, False)
        listing = runner.invoke(app, ["profiles", "list"]).stdout
        assert "shop" in listing and "example.com" in listing and "Mine" in listing
        assert runner.invoke(app, ["profiles", "delete", "shop"]).stdout == "Deleted shop\n"
        assert "Profile not found" in runner.invoke(app, ["profiles", "show", "shop"]).stderr


class TestAdminCommands:
    def test_life_of_a_key(self, api, monkeypatch):
        args = ["-s", "scrape", "--allow-domain", "a.com", "--block-domain", "b.a.com", "--rpm", "5", "--expires-in-days", "2"]
        made = _api_json("keys", "create", "bot", *args)
        assert (made["scopes"], made["allowed_domains"], made["rate_limit_rpm"]) == (["scrape"], ["a.com"], 5)
        listing = runner.invoke(app, ["keys", "list"]).stdout
        assert made["id"] in listing and "bot" in listing and made["key"] not in listing and "Scopes a key can have: " in listing
        assert "Unknown scopes" in runner.invoke(app, ["keys", "create", "x", "-s", "nope"]).stderr
        monkeypatch.setattr(client, "auth_headers", lambda: {"Authorization": f"Bearer {made['key']}"})
        assert "needs the admin key" in runner.invoke(app, ["keys", "list"]).stderr

    def test_revoke(self, api):
        id = _api_json("keys", "create", "bot")["id"]
        assert runner.invoke(app, ["keys", "revoke", id]).stdout == f"Revoked {id}\n"
        assert runner.invoke(app, ["keys", "revoke", id]).exit_code == 1

    def test_activity_and_queue(self, api):
        runner.invoke(app, ["crawl", "status", "a" * 12])
        entries = _api_json("activity", "--errors", "--endpoint", "/crawl/{job_id}", "--json")["requests"]
        assert [(entry["status"], entry["key_id"]) for entry in entries] == [(404, "admin")]
        assert "404" in runner.invoke(app, ["activity", "--status", "404"]).stdout
        assert "Worker: not running" in runner.invoke(app, ["queue"]).stdout
        assert set(_api_json("queue", "--json")["jobs"]) == {"crawl", "batch", "batch_extract", "agent"}

    def test_api_url_can_be_given_to_single_commands(self, monkeypatch):
        monkeypatch.setattr(settings, "mcp_api_url", "http://localhost:8000")
        result = runner.invoke(app, ["queue", "--api-url", "http://127.0.0.1:1"])
        assert (result.exit_code, settings.mcp_api_url) == (1, "http://127.0.0.1:1")

    def test_webhook_deliveries(self, api, monkeypatch):
        attempt = {"at": 1, "status_code": 500, "error": None, "duration_ms": 2.0, "accepted": False}
        delivery = {"id": "d1", "url": "https://hook.example/T0PSECRET", "status": "failed", "attempts": [attempt], "created_at": 1, "payload": {"job_id": "j"}}
        monkeypatch.setattr("pawgrab.api.webhooks.webhook_log.search", AsyncMock(return_value=([delivery], 1)))
        monkeypatch.setattr("pawgrab.api.webhooks.webhook_log.get", AsyncMock(return_value=delivery))
        monkeypatch.setattr("pawgrab.api.webhooks.webhook.redeliver", AsyncMock(return_value=True))
        monkeypatch.setattr("pawgrab.api.webhooks.webhook.send_test", AsyncMock(return_value=attempt))
        listing = runner.invoke(app, ["webhooks", "list", "--status", "failed"]).stdout
        assert "d1" in listing and "500" in listing and "T0PSECRET" not in listing
        assert _api_json("webhooks", "show", "d1")["payload"] == {"job_id": "j"}
        assert _api_json("webhooks", "redeliver", "d1")["id"] == "d1"
        result = runner.invoke(app, ["webhooks", "test", "https://hook.example"])
        assert (result.exit_code, json.loads(result.stdout)["delivered"]) == (1, False)


class TestInitCommand:
    def test_dry_run_emits_mcp_config(self):
        result = runner.invoke(app, ["init", "--dry-run"])
        assert result.exit_code == 0
        assert "pawgrab" in result.output
        assert "mcpServers" in result.output


class TestOpenAPICommand:
    def test_dumps_schema(self):
        result = runner.invoke(app, ["openapi"])
        assert result.exit_code == 0
        assert "openapi" in result.output


class TestServeCommand:
    def test_calls_uvicorn_with_port(self):
        with patch.object(settings, "allow_unauthenticated", True), patch("uvicorn.run") as mock_run:
            runner.invoke(app, ["serve", "--port", "9000"])

        mock_run.assert_called_once()
        call_args = mock_run.call_args
        assert 9000 in call_args.args or call_args.kwargs.get("port") == 9000

    def test_default_host(self):
        with patch.object(settings, "allow_unauthenticated", True), patch("uvicorn.run") as mock_run:
            runner.invoke(app, ["serve"])

        call_args = mock_run.call_args
        assert "0.0.0.0" in call_args.args or call_args.kwargs.get("host") == "0.0.0.0"

    def test_refuses_public_bind_without_auth(self):
        """Fail closed: no api_key + public interface + no opt-in => exit 1, no serve."""

        with (
            patch.object(settings, "api_key", ""),
            patch.object(settings, "allow_unauthenticated", False),
            patch("uvicorn.run") as mock_run,
        ):
            result = runner.invoke(app, ["serve"])
        assert result.exit_code == 1
        mock_run.assert_not_called()

    def test_allows_loopback_without_auth(self):
        with (
            patch.object(settings, "api_key", ""),
            patch.object(settings, "allow_unauthenticated", False),
            patch("uvicorn.run") as mock_run,
        ):
            runner.invoke(app, ["serve", "--host", "127.0.0.1"])
        mock_run.assert_called_once()

    def test_host_and_port_come_from_the_settings(self, monkeypatch):
        monkeypatch.setattr(settings, "host", "127.0.0.1")
        monkeypatch.setattr(settings, "port", 9123)
        with patch("uvicorn.run") as mock_run:
            runner.invoke(app, ["serve"])
        assert (mock_run.call_args.kwargs["host"], mock_run.call_args.kwargs["port"]) == ("127.0.0.1", 9123)


class TestMcpCommand:
    def test_missing_extra_is_explained(self):
        with patch("pawgrab.mcp.server._server_class", side_effect=RuntimeError('install "pawgrab[mcp]"')):
            result = runner.invoke(app, ["mcp"])
        assert (result.exit_code, result.stdout) == (1, "")
        assert "pawgrab[mcp]" in result.stderr


class TestHelpOutput:
    def test_main_help(self):
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "scrape" in result.output
        assert "agent" in result.output
        assert "serve" in result.output

    def test_scrape_help(self):
        result = runner.invoke(app, ["scrape", "--help"])
        assert result.exit_code == 0
        assert "URL" in result.output

    def test_agent_help(self):
        result = runner.invoke(app, ["agent", "--help"])
        assert result.exit_code == 0
        assert "prompt" in result.output.lower()
