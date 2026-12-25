from __future__ import annotations

from functools import partial

import orjson
import typer

from pawgrab.cli.common import build, choices, console, errors, given, read_json
from pawgrab.cli.remote import JSON, LIMIT, PAGE, call, connect, more, print_json, print_list, when
from pawgrab.models.monitors import CreateMonitorRequest, MonitorChange, MonitorSchedule, SearchTarget, UpdateMonitorRequest

app = typer.Typer(help="Watch pages, sitemaps, extracted fields and searches for changes. Needs a running Pawgrab API and worker.", no_args_is_help=True)
TargetType = choices(MonitorChange, "target_type")
TimeRange = choices(SearchTarget, "time_range")

_ID = typer.Argument(..., help="Monitor ID")
_EVERY = typer.Option(None, "--every", min=1, max=525_600, help="Minutes between runs; a new monitor runs once a day by default")
_CRON = typer.Option(None, "--cron", help='Five-field cron expression instead of --every, e.g. "0 9 * * 1-5"')
_TIMEZONE = typer.Option(None, "--timezone", help="Time zone of --cron (default: UTC)")


app.callback()(connect)
_call = partial(call, "/monitors")


def _schedule(every: int | None, cron: str | None, timezone: str | None) -> dict | None:
    """The schedule given on the command line, or None when there is none."""
    if every is None and cron is None and timezone is None:
        return None
    return build(MonitorSchedule, interval_minutes=every, cron=cron, timezone=timezone).model_dump(exclude_none=True)


@app.command()
def create(
    target: str = typer.Argument(..., help="URL to watch, or the query of a search monitor"),
    type: TargetType = typer.Option("page", "--type", "-t", help="What to compare: a page's text, a sitemap's URLs, extracted fields or search results"),
    name: str | None = typer.Option(None, "--name", help="Name of the monitor (default: the target)"),
    every: int | None = _EVERY,
    cron: str | None = _CRON,
    timezone: str | None = _TIMEZONE,
    goal: str | None = typer.Option(None, "--goal", help="The changes that matter, in plain language. Needs a language model"),
    webhook: str | None = typer.Option(None, "--webhook", help="URL to POST changed, failed and recovered events to"),
    selector: list[str] = typer.Option(None, "--selector", "-s", help="page: CSS selector of a region to watch; repeatable (default: the main content)"),
    exclude_selector: list[str] = typer.Option(None, "--exclude-selector", help="page: CSS selector to leave out; repeatable"),
    whole_page: bool = typer.Option(False, "--whole-page", help="page: watch everything, not only the main content"),
    ignore: list[str] = typer.Option(None, "--ignore", help="page, extract: regular expression whose matches never count, such as a timestamp; repeatable"),
    js: bool | None = typer.Option(None, "--js/--no-js", help="page, extract: force or skip JavaScript rendering (default: auto-detect)"),
    include_path: list[str] = typer.Option(None, "--include-path", help="sitemap: only watch paths matching this regular expression; repeatable"),
    exclude_path: list[str] = typer.Option(None, "--exclude-path", help="sitemap: leave out paths matching this regular expression; repeatable"),
    schema: str | None = typer.Option(None, "--schema", help="extract: JSON schema of the fields, as JSON or @file. Needs a language model"),
    prompt: str | None = typer.Option(None, "--prompt", help="extract: instructions for reading the fields"),
    results: int | None = typer.Option(None, "--results", min=1, max=20, help="search: number of results to watch (default: 10)"),
    time_range: TimeRange | None = typer.Option(None, "--time-range", help="search: only recent results"),
    region: str | None = typer.Option(None, "--region", help="search: region and language, e.g. uk-en (default: us-en)"),
    include_domain: list[str] = typer.Option(None, "--include-domain", help="search: only this domain; repeatable"),
    exclude_domain: list[str] = typer.Option(None, "--exclude-domain", help="search: leave out this domain; repeatable"),
):
    """Create a monitor. The first run stores a baseline; later runs report what changed."""
    options = {
        "type": type.value,
        "query" if type == "search" else "url": target,
        "include_selectors": selector,
        "exclude_selectors": exclude_selector,
        "only_main_content": False if whole_page else None,
        "ignore_patterns": ignore,
        "wait_for_js": js,
        "include_path_patterns": include_path,
        "exclude_path_patterns": exclude_path,
        "json_schema": read_json(schema, "--schema"),
        "prompt": prompt,
        "num_results": results,
        "time_range": time_range and time_range.value,
        "region": region,
        "include_domains": include_domain,
        "exclude_domains": exclude_domain,
    }
    request = build(
        CreateMonitorRequest,
        name=name or target[:200],
        target=given(**options),
        schedule=_schedule(every, cron, timezone),
        goal=goal,
        webhook_url=webhook,
    )
    print_json(_call("POST", json=request.model_dump(mode="json", exclude_unset=True)))


@app.command("list")
def list_monitors(
    type: TargetType | None = typer.Option(None, "--type", "-t", help="Only monitors of this type"),
    page: int = PAGE,
    limit: int = LIMIT,
    json_output: bool = JSON,
):
    """List monitors, newest first."""
    body = _call("GET", target_type=type and type.value, page=page, limit=limit)
    rows = (
        (m["monitor_id"], m["name"], m["target"]["type"], "failing" if m["consecutive_failures"] else m["status"], when(m["last_change_at"]), when(m["next_run_at"]))
        for m in body["monitors"]
    )
    print_list(body, json_output, ("ID", "Name", "Type", "Status", "Last change", "Next run"), rows, "monitors")


@app.command()
def show(
    monitor_id: str = _ID,
    snapshot: bool = typer.Option(False, "--snapshot", help="Include the stored snapshot that runs compare with"),
):
    """Print a monitor with its schedule and health as JSON."""
    print_json(_call("GET", monitor_id, include_snapshot=snapshot))


@app.command()
def changes(
    monitor_id: str = _ID,
    page: int = PAGE,
    limit: int = typer.Option(10, "--limit", "-n", min=1, max=100, help="Items per page"),
    json_output: bool = JSON,
):
    """Show what changed, newest first."""
    body = _call("GET", monitor_id, "changes", page=page, limit=limit)
    if json_output:
        print_json(body)
        return
    for change in body["changes"]:
        typer.echo(f"{when(change['detected_at'])}  {change['summary']}")
        for field in change["fields"]:
            typer.echo(f"  {field['path']}: {orjson.dumps(field['old']).decode()} -> {orjson.dumps(field['new']).decode()}")
        for sign, urls in (("+", change["added_urls"]), ("-", change["removed_urls"]), ("+", [hit["url"] for hit in change["new_results"]])):
            for url in urls:
                typer.echo(f"  {sign} {url}")
        if change["diff"]:
            typer.echo(change["diff"])
        typer.echo("")
    if not body["changes"]:
        errors.print("[dim]No changes so far.[/dim]")
    more(body, "changes")


@app.command()
def runs(monitor_id: str = _ID, page: int = PAGE, limit: int = LIMIT):
    """Print a monitor's latest runs, newest first, as JSON."""
    print_json(_call("GET", monitor_id, "runs", page=page, limit=limit))


@app.command()
def run(monitor_id: str = _ID):
    """Queue a run now, paused or not, without moving the schedule."""
    print_json(_call("POST", monitor_id, "run"))


@app.command()
def update(
    monitor_id: str = _ID,
    name: str | None = typer.Option(None, "--name", help="New name"),
    every: int | None = _EVERY,
    cron: str | None = _CRON,
    timezone: str | None = _TIMEZONE,
    goal: str | None = typer.Option(None, "--goal", help='New goal; "" removes it'),
    webhook: str | None = typer.Option(None, "--webhook", help='New webhook URL; "" removes it'),
):
    """Change a monitor's name, schedule, goal or webhook."""
    fields = given(name=name, schedule=_schedule(every, cron, timezone), goal=goal, webhook_url=webhook)
    if not fields:
        raise typer.BadParameter("give at least one option to change")
    removed = {field: None for field in ("goal", "webhook_url") if fields.get(field) == ""}
    changed = build(UpdateMonitorRequest, **{field: value for field, value in fields.items() if field not in removed})
    print_json(_call("PATCH", monitor_id, json={**changed.model_dump(mode="json", exclude_unset=True), **removed}))


@app.command()
def pause(monitor_id: str = _ID):
    """Stop the scheduled runs of a monitor."""
    print_json(_call("PATCH", monitor_id, json={"status": "paused"}))


@app.command()
def resume(monitor_id: str = _ID):
    """Resume a paused monitor with a run right away."""
    print_json(_call("PATCH", monitor_id, json={"status": "active"}))


@app.command()
def delete(monitor_id: str = _ID):
    """Delete a monitor with its snapshot, runs and changes."""
    console.print(_call("DELETE", monitor_id)["message"])
