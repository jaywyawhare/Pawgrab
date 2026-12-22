from unittest.mock import AsyncMock, patch

from typer.testing import CliRunner

from pawgrab.cli.main import app
from pawgrab.config import settings
from pawgrab.models.agent import AgentResponse
from pawgrab.models.scrape import ScrapeResponse

runner = CliRunner()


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

    def test_failures_exit_1_and_keep_stdout_clean(self):
        for kwargs in ({"error": Exception("Connection refused")}, {"response": ScrapeResponse(success=False, url="u", error="Connection refused")}):
            result, _ = self._run(**kwargs)
            assert (result.exit_code, result.stdout) == (1, "")
            assert "Connection refused" in result.stderr


class TestAgentCommand:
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
