from __future__ import annotations

import base64
import shutil
import subprocess
from pathlib import Path

import orjson
import typer
from rich.markup import escape

from pawgrab.cli import admin, browsers, data, jobs, monitors
from pawgrab.cli.common import build, choices, console, content_field, errors, fail, given, print_content, read_json, run
from pawgrab.cli.remote import API_URL, write
from pawgrab.models.agent import AgentRequest, Effort
from pawgrab.models.common import OutputFormat
from pawgrab.models.document import OcrMode
from pawgrab.models.page_outputs import ScrapeOutputs
from pawgrab.models.render import PdfOptions, RenderOptions
from pawgrab.models.scrape import ScrapeRequest

app = typer.Typer(name="pawgrab", help="Web scraping API")
ColorScheme = choices(RenderOptions, "color_scheme")
WaitUntil = choices(RenderOptions, "wait_until")
Paper = choices(PdfOptions, "format")

_BROWSER = "Browser rendering"
_CAPTURE = "Screenshot and PDF"
_FILES = "Files such as PDFs"


def _viewport(value: str | None) -> dict[str, int] | None:
    """A size such as 1280x800."""
    if value is None:
        return None
    width, _, height = value.lower().partition("x")
    if not (width.isdecimal() and height.isdecimal()):
        raise typer.BadParameter("--viewport must look like 1280x800")
    return {"width": int(width), "height": int(height)}


def _screenshot_fields(path: str | None, selector: str | None, quality: int | None, full_page: bool | None) -> dict:
    """Request fields for a screenshot whose image format follows from the file's extension."""
    if path is None:
        if selector or quality or full_page is not None:
            raise typer.BadParameter("--screenshot-selector, --quality and --full-page need --screenshot")
        return {}
    kind = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}.get(Path(path).suffix.lower())
    if kind is None:
        raise typer.BadParameter("--screenshot needs a file name ending in .png, .jpg or .webp")
    options = given(format=None if kind == "png" else kind, selector=selector, quality=quality)
    return {"screenshot": True, "screenshot_fullpage": full_page, "screenshot_options": options or None}


def _pdf_fields(path: str | None, paper: str | None, landscape: bool) -> dict:
    options = given(format=paper, landscape=landscape or None)
    if options and not path:
        raise typer.BadParameter("--paper and --landscape need --pdf")
    return {"pdf": True, "pdf_options": options or None} if path else {}


@app.command()
def scrape(
    url: str = typer.Argument(..., help="URL to scrape"),
    format: OutputFormat | None = typer.Option(None, "--format", "-f", help="Output format (default: markdown)"),
    js: bool | None = typer.Option(None, "--js/--no-js", help="Force or skip JavaScript rendering (default: auto-detect)"),
    timeout: int = typer.Option(30_000, "--timeout", min=1_000, max=120_000, help="Timeout in milliseconds"),
    links: bool = typer.Option(False, "--links", help="Print the page's links"),
    images: bool = typer.Option(False, "--images", help="Print the page's images"),
    image_dimensions: bool = typer.Option(False, "--image-dimensions", help="Like --images, reading missing sizes from the files"),
    emails: bool = typer.Option(False, "--emails", help="Print the email addresses on the page"),
    phone_numbers: bool = typer.Option(False, "--phones", help="Print the phone numbers on the page"),
    page_metadata: bool = typer.Option(False, "--metadata", help="Print Open Graph and Twitter tags, headings, JSON-LD and microdata"),
    raw_html: bool = typer.Option(False, "--raw-html", help="Print the page's HTML before cleaning"),
    rules: str | None = typer.Option(None, "--rules", help='CSS rules for named fields, as JSON or @file, e.g. \'{"title": "h1", "next": "a.next@href"}\''),
    keep_links: bool = typer.Option(True, "--keep-links/--drop-links", help="Keep links in markdown, or only their text"),
    keep_images: bool = typer.Option(True, "--keep-images/--drop-images", help="Keep or drop images in markdown"),
    screenshot: str | None = typer.Option(None, "--screenshot", help="Save a screenshot to this .png, .jpg or .webp file", rich_help_panel=_CAPTURE),
    screenshot_selector: str | None = typer.Option(None, "--screenshot-selector", help="Only capture the first element matching this CSS selector", rich_help_panel=_CAPTURE),
    full_page: bool | None = typer.Option(None, "--full-page/--visible-part", help="Capture the whole page (default) or what fits the window", rich_help_panel=_CAPTURE),
    quality: int | None = typer.Option(None, "--quality", min=1, max=100, help="Compression quality of a .jpg or .webp screenshot", rich_help_panel=_CAPTURE),
    pdf: str | None = typer.Option(None, "--pdf", help="Save the page as a PDF to this file", rich_help_panel=_CAPTURE),
    paper: Paper | None = typer.Option(None, "--paper", help="Paper size of the PDF (default: Letter)", rich_help_panel=_CAPTURE),
    landscape: bool = typer.Option(False, "--landscape", help="Print the PDF in landscape", rich_help_panel=_CAPTURE),
    viewport: str | None = typer.Option(None, "--viewport", help="Browser window size, e.g. 1280x800", rich_help_panel=_BROWSER),
    mobile: bool = typer.Option(False, "--mobile", help="Browse as a phone", rich_help_panel=_BROWSER),
    color_scheme: ColorScheme | None = typer.Option(None, "--color-scheme", help="Preferred color scheme reported to the page", rich_help_panel=_BROWSER),
    wait_until: WaitUntil | None = typer.Option(None, "--wait-until", help="Page state to reach before reading (default: adaptive)", rich_help_panel=_BROWSER),
    wait_for: str | None = typer.Option(None, "--wait-for", help="Wait until an element matching this CSS selector is visible", rich_help_panel=_BROWSER),
    block_popups: bool = typer.Option(False, "--block-popups", help="Decline cookie banners and close newsletter popups", rich_help_panel=_BROWSER),
    block_ads: bool = typer.Option(False, "--block-ads", help="Block ad requests and remove ad slots", rich_help_panel=_BROWSER),
    network_url: list[str] = typer.Option(
        None, "--network-url", help="Print the responses whose URL matches this pattern, where * matches anything; repeatable, up to 10", rich_help_panel=_BROWSER
    ),
    profile: str | None = typer.Option(None, "--profile", help="Saved browser profile whose login to use. Needs Redis", rich_help_panel=_BROWSER),
    file_pages: str | None = typer.Option(None, "--pages", help="Pages, slides or sheets to read when the URL is a file, e.g. 1-5,8,12-", rich_help_panel=_FILES),
    ocr: OcrMode | None = typer.Option(None, "--ocr", help="Reading of scans when the URL is a file or image (default: local)", rich_help_panel=_FILES),
):
    """Scrape a single URL with the same pipeline as POST /scrape and print the result.

    Asking for page outputs such as --links prints one JSON object with them. Add --format to include the content too.
    """
    from pawgrab.dependencies import try_browser_pool, try_proxy_pool
    from pawgrab.engine.scrape_service import scrape_url

    chosen = {"links": links, "images": images, "image_dimensions": image_dimensions, "emails": emails, "phone_numbers": phone_numbers}
    chosen |= {"page_metadata": page_metadata, "raw_html": raw_html, "parse_rules": read_json(rules, "--rules"), "network_urls": network_url}
    content = format or OutputFormat.MARKDOWN
    request = build(
        ScrapeRequest,
        url=url,
        formats=[content],
        wait_for_js=js,
        timeout=timeout,
        **chosen,
        include_links=keep_links,
        include_images=keep_images,
        **_screenshot_fields(screenshot, screenshot_selector, quality, full_page),
        **_pdf_fields(pdf, paper, landscape),
        viewport=_viewport(viewport),
        mobile=mobile,
        color_scheme=color_scheme,
        wait_until=wait_until,
        wait_for_selector=wait_for,
        block_popups=block_popups,
        block_ads=block_ads,
        profile=profile,
        document=given(pages=file_pages, ocr=ocr) or None,
    )
    needs_browser = request.screenshot or request.pdf or bool(request.requested())
    if needs_browser and js is False:
        raise typer.BadParameter("--no-js cannot be combined with options that need the browser")

    async def work():
        pool = None if js is False else await try_browser_pool()
        if needs_browser and pool is None:
            raise RuntimeError("these options need a browser, and none could be started: run `patchright install chromium`")
        return await scrape_url(str(request.url), **request.scrape_arguments(), browser_pool=pool, proxy_pool=await try_proxy_pool())

    response = run(work)
    for warning in response.warnings:
        errors.print("[yellow]Warning:[/yellow]", escape(warning))
    if not response.success:
        raise fail(response.error or "the page could not be scraped")
    if any(chosen.values()):
        wanted = {"url", "network_responses", *ScrapeOutputs.model_fields, *([content_field(content)] if format else [])}
        typer.echo(response.model_dump_json(indent=2, include=wanted, exclude_none=True))
    else:
        print_content(response, content)
    for path, name, image in ((screenshot, "screenshot", response.screenshot_base64), (pdf, "PDF", response.pdf_base64)):
        if path and not image:
            raise fail(f"the page gave no {name}")
        if path:
            write(base64.b64decode(image), path)


@app.command()
def agent(
    prompt: str = typer.Argument(..., help="Natural-language research goal"),
    url: list[str] = typer.Option(None, "--url", "-u", help="Seed URL(s); repeatable"),
    effort: Effort | None = typer.Option(None, "--effort", "-e", help="Step budget (default: PAWGRAB_AGENT_DEFAULT_EFFORT)"),
    schema: str | None = typer.Option(None, "--schema", help="JSON schema of the result, as JSON or @file"),
    allowed_domain: list[str] = typer.Option(None, "--allowed-domain", help="Only read this domain; repeatable"),
    only_urls: bool = typer.Option(False, "--only-urls", help="Read the given pages and nothing else"),
    max_tokens: int | None = typer.Option(None, "--max-tokens", min=2_000, max=5_000_000, help="Stop researching near this many language model tokens"),
    max_seconds: int | None = typer.Option(None, "--max-seconds", min=5, max=7_200, help="Time limit"),
):
    """Run the agentic extractor locally (navigates pages to satisfy the goal). For a background run on a server, see `pawgrab agent-jobs`."""
    from pawgrab.ai.agent import run_agent
    from pawgrab.dependencies import try_browser_pool

    request = build(
        AgentRequest,
        prompt=prompt,
        urls=url,
        effort=effort,
        schema=read_json(schema, "--schema"),
        allowed_domains=allowed_domain,
        only_urls=only_urls,
        max_tokens=max_tokens,
        max_seconds=max_seconds,
    )

    async def work():
        return await run_agent(
            prompt=request.prompt,
            urls=[str(seed) for seed in request.urls],
            json_schema=request.json_schema,
            effort=request.effort,
            max_steps=request.max_steps,
            allowed_domains=request.allowed_domains,
            timeout=request.timeout,
            browser_pool=await try_browser_pool(),
            only_urls=request.only_urls,
            max_tokens=request.max_tokens,
            max_seconds=request.max_seconds,
        )

    console.print_json(orjson.dumps(run(work).model_dump()).decode())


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
def mcp(api_url: str | None = API_URL):
    """Run the MCP server (stdio) that gives AI agents the Pawgrab tools.

    Needs a running Pawgrab API (see `pawgrab serve`) and the mcp extra: pip install "pawgrab[mcp]".
    """
    from pawgrab.mcp.server import build_server

    try:
        server = build_server()
    except RuntimeError as exc:
        raise fail(str(exc)) from exc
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


app.add_typer(data.app)
app.add_typer(admin.app)
app.add_typer(jobs.crawl, name="crawl")
app.add_typer(jobs.batch, name="batch")
app.add_typer(jobs.agent, name="agent-jobs")
app.add_typer(monitors.app, name="monitors")
app.add_typer(browsers.sessions, name="sessions")
app.add_typer(browsers.profiles, name="profiles")
app.add_typer(admin.keys, name="keys")
app.add_typer(admin.webhooks, name="webhooks")

if __name__ == "__main__":
    app()
