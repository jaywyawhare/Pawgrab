from __future__ import annotations

import sys
from functools import partial
from pathlib import Path

import typer

from pawgrab.cli.common import given, read_json
from pawgrab.cli.remote import JSON, LIMIT, PAGE, WAIT, call, connect, download, finish, more, print_job, print_json, print_list, when
from pawgrab.models.agent import Effort
from pawgrab.models.common import OutputFormat, WebhookEvent
from pawgrab.models.crawl import CrawlStrategyType, SitemapMode

_NEEDS = "Needs a running Pawgrab API and worker."
crawl = typer.Typer(help=f"Crawl whole sites as background jobs. {_NEEDS}", no_args_is_help=True)
batch = typer.Typer(help=f"Scrape lists of URLs as background jobs. {_NEEDS}", no_args_is_help=True)
agent = typer.Typer(help=f"Run the research agent as background jobs. {_NEEDS}", no_args_is_help=True)
for group in (crawl, batch, agent):
    group.callback()(connect)

_ID = typer.Argument(..., help="Job ID")
_FORMATS = typer.Option(None, "--format", "-f", help="Output format; repeatable (default: markdown)")
_WEBHOOK = typer.Option(None, "--webhook", help="URL to POST the outcome to")
_EVENTS = typer.Option(None, "--webhook-event", help="Event to POST; repeatable (default: only the final one)")
_SCRAPE_OPTIONS = typer.Option(None, "--scrape-options", help="Any POST /scrape option for every page, as JSON or @file, e.g. '{\"links\": true}'")
_INCLUDE_PATH = typer.Option(None, "--include-path", help="Only follow paths matching this regular expression; repeatable")
_EXCLUDE_PATH = typer.Option(None, "--exclude-path", help="Skip paths matching this regular expression; repeatable")


def _start(path: str, body: dict, wait: bool, job_path: str | None = None) -> None:
    """Start a job and print the answer, or the finished job when asked to wait."""
    started = call(path, "POST", json=body)
    if not wait:
        print_json(started)
        return
    typer.echo(f"Started {started['job_id']}", err=True)
    finish(job_path or path, started["job_id"])


def _add_commands(app: typer.Typer, path: str) -> None:
    """Add the commands that crawls and batches share."""

    @app.command()
    def status(job_id: str = _ID):
        """Print a job's status and counts as JSON."""
        print_job(call(path, "GET", job_id, limit=1))

    @app.command()
    def results(job_id: str = _ID, page: int = PAGE, limit: int = LIMIT):
        """Print a job's status and one page of its results as JSON."""
        print_json(call(path, "GET", job_id, page=page, limit=limit))

    @app.command()
    def errors(job_id: str = _ID, page: int = PAGE, limit: int = LIMIT, json_output: bool = JSON):
        """List the pages that failed or were refused, with the reason."""
        body = call(path, "GET", job_id, "errors", page=page, limit=limit)
        if json_output:
            print_json(body)
            return
        for failed in body["errors"]:
            typer.echo(f"{failed['url']}  {failed['code']}: {failed['error']}")
        more(body, "errors")

    @app.command("download")
    def save(job_id: str = _ID, out: str = typer.Option("-", "--out", "-o", help="Output path, or '-' for stdout")):
        """Save every result so far as NDJSON, one page per line."""
        download(path, job_id, "download", out=out)

    @app.command()
    def cancel(job_id: str = _ID):
        """Stop a job; the results it has are kept."""
        print_json(call(path, "DELETE", job_id))


@crawl.command("start")
def start_crawl(
    url: str = typer.Argument(..., help="URL to start from"),
    limit: int | None = typer.Option(None, "--limit", "-n", min=1, help="Most pages to crawl (default: 10)"),
    depth: int | None = typer.Option(None, "--depth", "-d", min=1, max=10, help="Most links to follow from the start URL (default: 3)"),
    format: list[OutputFormat] = _FORMATS,
    prompt: str | None = typer.Option(None, "--prompt", help="What to crawl, in plain language; sets the options you leave out. Needs a language model"),
    include_path: list[str] = _INCLUDE_PATH,
    exclude_path: list[str] = _EXCLUDE_PATH,
    allowed_domain: list[str] = typer.Option(None, "--allowed-domain", help="Only follow links to this domain; repeatable"),
    blocked_domain: list[str] = typer.Option(None, "--blocked-domain", help="Never follow links to this domain; repeatable"),
    sitemap: SitemapMode | None = typer.Option(
        None, "--sitemap", help="Also crawl the sitemap's pages, never read it, or crawl only them (default: read it when the start page has no links)"
    ),
    ignore_query: bool = typer.Option(False, "--ignore-query", help="Treat URLs that differ only in their query string as one page"),
    dedupe: bool = typer.Option(False, "--dedupe", help="Also treat index files, letter case and session IDs in URLs as the same page"),
    strategy: CrawlStrategyType | None = typer.Option(None, "--strategy", help="Order of the pages (default: bfs)"),
    keyword: list[str] = typer.Option(None, "--keyword", help="Word that ranks pages with --strategy best_first; repeatable"),
    delay: float | None = typer.Option(None, "--delay", min=0, max=60, help="Seconds between page starts"),
    concurrency: int | None = typer.Option(None, "--concurrency", min=1, max=100, help="Pages fetched at once, up to the server's limit"),
    max_duration: int | None = typer.Option(None, "--max-duration", min=10, help="Seconds after which the crawl ends with the pages it has"),
    profile: str | None = typer.Option(None, "--profile", help="Saved browser profile to use on every page"),
    scrape_options: str | None = _SCRAPE_OPTIONS,
    resume: str | None = typer.Option(None, "--resume", help="ID of an ended crawl to continue"),
    webhook: str | None = _WEBHOOK,
    webhook_event: list[WebhookEvent] = _EVENTS,
    wait: bool = WAIT,
):
    """Start a crawl and print its job ID."""
    body = given(
        url=url,
        max_pages=limit,
        max_depth=depth,
        formats=format,
        prompt=prompt,
        include_path_patterns=include_path,
        exclude_path_patterns=exclude_path,
        allowed_domains=allowed_domain,
        blocked_domains=blocked_domain,
        sitemap=sitemap,
        ignore_query_parameters=ignore_query or None,
        dedupe_similar_urls=dedupe or None,
        strategy=strategy,
        keywords=keyword,
        delay=delay,
        max_concurrency=concurrency,
        max_duration=max_duration,
        profile=profile,
        scrape_options=read_json(scrape_options, "--scrape-options"),
        resume_job_id=resume,
        webhook_url=webhook,
        webhook_events=webhook_event,
    )
    _start("/crawl", body, wait)


@crawl.command()
def preview(url: str = typer.Argument(..., help="URL to start from"), prompt: str = typer.Argument(..., help="What to crawl, in plain language")):
    """Print the settings that `start --prompt` would use, without crawling."""
    print_json(call("/crawl", "POST", "preview", json={"url": url, "prompt": prompt})["settings"])


@crawl.command("list")
def list_crawls(
    active: bool = typer.Option(False, "--active", help="Only crawls that are queued or running, with their progress"),
    page: int = PAGE,
    limit: int = LIMIT,
    json_output: bool = JSON,
):
    """List crawls, newest first."""
    if active:
        body = call("/crawl", "GET", "active", limit=limit)
        rows = ((c["job_id"], c["url"], c["status"], f"{c['pages_scraped']}/{c['max_pages']}", when(c["created_at"])) for c in body["crawls"])
        print_list(body, json_output, ("ID", "URL", "Status", "Pages", "Started"), rows)
        return
    body = call("/crawl", "GET", page=page, limit=limit)
    print_list(body, json_output, ("ID", "Status", "Started"), ((c["job_id"], c["status"], when(c["created_at"])) for c in body["jobs"]), "crawls")


@batch.command("start")
def start_batch(
    urls: list[str] = typer.Argument(None, help="URLs to scrape"),
    file: str | None = typer.Option(None, "--file", help="File with one URL per line, or '-' for stdin"),
    format: list[OutputFormat] = _FORMATS,
    js: bool | None = typer.Option(None, "--js/--no-js", help="Force or skip JavaScript rendering (default: auto-detect)"),
    concurrency: int | None = typer.Option(None, "--concurrency", min=1, max=100, help="Pages fetched at once, up to the server's limit"),
    skip_invalid: bool = typer.Option(False, "--skip-invalid", help="Leave malformed URLs out instead of refusing the batch"),
    scrape_options: str | None = _SCRAPE_OPTIONS,
    webhook: str | None = _WEBHOOK,
    webhook_event: list[WebhookEvent] = _EVENTS,
    wait: bool = WAIT,
):
    """Start a batch and print its job ID."""
    try:
        lines = "" if file is None else sys.stdin.read() if file == "-" else Path(file).read_text()
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(f"--file is not readable: {exc}") from None
    listed = [*(urls or []), *(line.strip() for line in lines.splitlines() if line.strip())]
    if not listed:
        raise typer.BadParameter("give at least one URL, or --file")
    body = given(
        urls=listed,
        formats=format,
        wait_for_js=js,
        max_concurrency=concurrency,
        ignore_invalid_urls=skip_invalid or None,
        scrape_options=read_json(scrape_options, "--scrape-options"),
        webhook_url=webhook,
        webhook_events=webhook_event,
    )
    _start("/batch/scrape", body, wait, "/batch")


_agent = partial(call, "/agent/jobs")


@agent.command("start")
def start_agent(
    prompt: str = typer.Argument(..., help="What to find out"),
    url: list[str] = typer.Option(None, "--url", "-u", help="Page to start from; repeatable"),
    schema: str | None = typer.Option(None, "--schema", help="JSON schema of the result, as JSON or @file"),
    effort: Effort | None = typer.Option(None, "--effort", "-e", help="Step budget (default: the server's)"),
    max_steps: int | None = typer.Option(None, "--max-steps", min=1, max=200, help="Exact step budget instead of --effort"),
    max_tokens: int | None = typer.Option(None, "--max-tokens", min=2_000, max=5_000_000, help="Stop researching near this many language model tokens"),
    max_seconds: int | None = typer.Option(None, "--max-seconds", min=5, max=7_200, help="Time limit"),
    allowed_domain: list[str] = typer.Option(None, "--allowed-domain", help="Only read this domain; repeatable"),
    only_urls: bool = typer.Option(False, "--only-urls", help="Read the given pages and nothing else"),
    webhook: str | None = _WEBHOOK,
    wait: bool = WAIT,
):
    """Start an agent run and print its job ID."""
    body = given(
        prompt=prompt,
        urls=url,
        schema=read_json(schema, "--schema"),
        effort=effort,
        max_steps=max_steps,
        max_tokens=max_tokens,
        max_seconds=max_seconds,
        allowed_domains=allowed_domain,
        only_urls=only_urls or None,
        webhook_url=webhook,
    )
    _start("/agent/jobs", body, wait)


@agent.command("list")
def list_agents(page: int = PAGE, limit: int = LIMIT, json_output: bool = JSON):
    """List agent jobs, newest first."""
    body = _agent("GET", page=page, limit=limit)
    rows = ((j["job_id"], j["status"], j["prompt"], when(j["created_at"]), when(j["finished_at"])) for j in body["jobs"])
    print_list(body, json_output, ("ID", "Status", "Prompt", "Started", "Ended"), rows, "jobs")


@agent.command()
def show(job_id: str = _ID):
    """Print an agent job and, once it has ended, its result as JSON."""
    print_json(_agent("GET", job_id))


@agent.command()
def trace(job_id: str = _ID, page: int = PAGE, limit: int = LIMIT, json_output: bool = JSON):
    """Show the steps an agent job has taken so far."""
    body = _agent("GET", job_id, "trace", page=page, limit=limit)
    if json_output:
        print_json(body)
        return
    for step in body["results"]:
        typer.echo(f"{step['elapsed_ms'] / 1000:.1f}s  {step['action']}{'' if step['ok'] else ' (failed)'}  {step['url'] or step['query'] or ''}  {step['reason']}".rstrip())
    more({**body, "total": body["total_results"]}, "steps")


@agent.command()
def cancel(job_id: str = _ID):
    """Stop an agent job; the steps it took stay readable."""
    print_json(_agent("DELETE", job_id))


_add_commands(crawl, "/crawl")
_add_commands(batch, "/batch")
