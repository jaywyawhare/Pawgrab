from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

import orjson
import structlog
import typer
from rich.console import Console
from rich.markup import escape

from pawgrab.models.agent import Effort
from pawgrab.models.common import OutputFormat

app = typer.Typer(name="pawgrab", help="Web scraping API")
console = Console()
errors = Console(stderr=True)
_Result = TypeVar("_Result")


def _run(work: Callable[[], Awaitable[_Result]]) -> _Result:
    """Run a command's work and release its resources, exiting with 1 on any failure."""
    from pawgrab.dependencies import shutdown_browser_pool, shutdown_proxy_pool
    from pawgrab.engine.fetcher import close_sessions
    from pawgrab.queue.manager import close_redis

    async def run() -> _Result:
        try:
            return await work()
        finally:
            await shutdown_browser_pool()
            await shutdown_proxy_pool()
            await close_sessions()
            await close_redis()

    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR),
        logger_factory=lambda *_: structlog.PrintLogger(sys.stderr),
    )
    try:
        return asyncio.run(run())
    except KeyboardInterrupt:
        errors.print("\n[dim]Interrupted[/dim]")
        raise typer.Exit(1) from None
    except Exception as exc:
        errors.print("[red]Error:[/red]", escape(str(exc) or type(exc).__name__))
        raise typer.Exit(1) from exc


@app.command()
def scrape(
    url: str = typer.Argument(..., help="URL to scrape"),
    format: OutputFormat = typer.Option(OutputFormat.MARKDOWN, "--format", "-f", help="Output format"),
    js: bool | None = typer.Option(None, "--js/--no-js", help="Force or skip JavaScript rendering (default: auto-detect)"),
    timeout: int = typer.Option(30_000, "--timeout", min=1_000, max=120_000, help="Timeout in milliseconds"),
):
    """Scrape a single URL with the same pipeline as POST /scrape and print the result."""
    from pawgrab.dependencies import try_browser_pool, try_proxy_pool
    from pawgrab.engine.scrape_service import scrape_url

    async def work():
        return await scrape_url(
            url,
            formats=[format],
            wait_for_js=js,
            timeout=timeout,
            browser_pool=None if js is False else await try_browser_pool(),
            proxy_pool=await try_proxy_pool(),
        )

    response = _run(work)
    for warning in response.warnings:
        errors.print("[yellow]Warning:[/yellow]", escape(warning))
    if not response.success:
        errors.print("[red]Error:[/red]", escape(response.error or "the page could not be scraped"))
        raise typer.Exit(1)
    output = {
        OutputFormat.JSON: response.json_data,
        OutputFormat.CSV: response.csv_data,
        OutputFormat.XML: response.xml_data,
    }.get(format, getattr(response, format.value, None))
    typer.echo(orjson.dumps(output, option=orjson.OPT_INDENT_2).decode() if format is OutputFormat.JSON else output or "")


@app.command()
def agent(
    prompt: str = typer.Argument(..., help="Natural-language research goal"),
    url: list[str] = typer.Option(None, "--url", "-u", help="Seed URL(s); repeatable"),
    effort: Effort | None = typer.Option(None, "--effort", "-e", help="Step budget (default: PAWGRAB_AGENT_DEFAULT_EFFORT)"),
):
    """Run the agentic extractor locally (navigates pages to satisfy the goal)."""
    from pawgrab.ai.agent import run_agent
    from pawgrab.config import settings
    from pawgrab.dependencies import try_browser_pool

    async def work():
        return await run_agent(
            prompt=prompt,
            urls=list(url or []),
            json_schema=None,
            effort=effort or Effort(settings.agent_default_effort),
            max_steps=None,
            allowed_domains=[],
            timeout=30_000,
            browser_pool=await try_browser_pool(),
        )

    console.print_json(orjson.dumps(_run(work).model_dump()).decode())


@app.command()
def doctor(
    json_output: bool = typer.Option(False, "--json", help="Emit the raw diagnostics as JSON"),
):
    """Report which capabilities are usable with the current configuration."""
    from pawgrab.engine.diagnostics import run_diagnostics

    report = run_diagnostics()
    if json_output:
        console.print_json(orjson.dumps(report).decode())
        return
    from rich.table import Table

    colors = {"ok": "green", "warn": "yellow", "off": "dim"}
    table = Table(title=f"Pawgrab capabilities: {report['status']}")
    table.add_column("Capability")
    table.add_column("Status")
    table.add_column("Detail")
    for name, cap in report["capabilities"].items():
        status = cap["status"]
        table.add_row(name, f"[{colors.get(status, 'white')}]{status}[/]", cap["message"])
    console.print(table)


@app.command()
def serve(
    host: str | None = typer.Option(None, "--host", "-h", help="Address to bind (default: PAWGRAB_HOST)"),
    port: int | None = typer.Option(None, "--port", "-p", help="Port to listen on (default: PAWGRAB_PORT)"),
    reload: bool = typer.Option(False, "--reload", help="Enable auto-reload"),
):
    """Start the Pawgrab API server."""
    import uvicorn

    from pawgrab.config import settings

    host, port = host or settings.host, port or settings.port
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if not settings.api_key and not settings.allow_unauthenticated and not loopback:
        console.print(
            "[red]Refusing to start:[/red] no PAWGRAB_API_KEY set and binding a "
            f"public interface ({host}). Set PAWGRAB_API_KEY, or "
            "PAWGRAB_ALLOW_UNAUTHENTICATED=true to run open, or bind 127.0.0.1."
        )
        raise typer.Exit(code=1)
    if not settings.api_key:
        console.print("[yellow]Warning:[/yellow] running without authentication (no PAWGRAB_API_KEY).")
    uvicorn.run("pawgrab.main:app", host=host, port=port, reload=reload)


@app.command()
def mcp(
    api_url: str = typer.Option(None, "--api-url", help="Running Pawgrab API to call (default: PAWGRAB_MCP_API_URL)"),
):
    """Run the MCP server (stdio) that gives AI agents the Pawgrab tools.

    Needs a running Pawgrab API (see `pawgrab serve`) and the mcp extra: pip install "pawgrab[mcp]".
    """
    from pawgrab.config import settings

    if api_url:
        settings.mcp_api_url = api_url
    from pawgrab.mcp.server import build_server

    try:
        server = build_server()
    except RuntimeError as exc:
        errors.print("[red]Error:[/red]", escape(str(exc)))
        raise typer.Exit(1) from exc
    server.run()


@app.command()
def init(
    install_browser: bool = typer.Option(False, "--browser", help="Also run `patchright install chromium`"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print what would be written without touching disk"),
):
    """Scaffold a .env and print an MCP client config to get agents running fast."""
    env_path = Path(".env")
    example = Path(".env.example")
    env_body = example.read_text() if example.exists() else "PAWGRAB_API_KEY=\nPAWGRAB_OPENAI_API_KEY=\n"

    if dry_run:
        console.print("[cyan]Would write[/cyan] .env with the following keys:")
        for line in env_body.splitlines():
            if line and not line.startswith("#") and "=" in line:
                console.print(f"  {line.split('=', 1)[0]}")
    elif env_path.exists():
        console.print("[yellow].env already exists, leaving it untouched.[/yellow]")
    else:
        if example.exists():
            shutil.copy(example, env_path)
        else:
            env_path.write_text(env_body)
        env_path.chmod(0o600)
        console.print("[green]Wrote .env[/green]. Set PAWGRAB_API_KEY before exposing the server, and PAWGRAB_OPENAI_API_KEY to enable /agent.")

    mcp_config = {
        "mcpServers": {
            "pawgrab": {
                "command": "pawgrab",
                "args": ["mcp"],
                "env": {"PAWGRAB_MCP_API_URL": "http://localhost:8000", "PAWGRAB_API_KEY": "the server's PAWGRAB_API_KEY, if set"},
            }
        }
    }
    console.print("\n[bold]MCP client config[/bold] (Claude Desktop / Cursor):")
    console.print_json(orjson.dumps(mcp_config, option=orjson.OPT_INDENT_2).decode())
    console.print("\nNext: [cyan]pawgrab serve[/cyan] in one terminal, then point your agent at the config above.")

    if install_browser and not dry_run:
        console.print("\n[dim]Installing Chromium via patchright…[/dim]")
        subprocess.run(["patchright", "install", "chromium"], check=False)


@app.command()
def openapi(
    out: str = typer.Option("-", "--out", "-o", help="Output path, or '-' for stdout"),
):
    """Dump the OpenAPI schema (the source of truth for all SDKs)."""
    from pawgrab.openapi import generate

    schema = orjson.dumps(generate(), option=orjson.OPT_INDENT_2)
    if out == "-":
        console.print_json(schema.decode())
    else:
        Path(out).write_bytes(schema + b"\n")
        console.print(f"[green]Wrote[/green] {out}")


if __name__ == "__main__":
    app()
