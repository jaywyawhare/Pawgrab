from __future__ import annotations

from functools import partial

import typer

from pawgrab.cli.common import errors, given
from pawgrab.cli.remote import API_URL, JSON, LIMIT, PAGE, call, connect, print_json, print_list, when
from pawgrab.models.webhook import DeliveryStatus

app = typer.Typer()
keys = typer.Typer(help="Manage API keys with their own scopes, domains and limits. Needs a running Pawgrab API and its admin key.", no_args_is_help=True)
webhooks = typer.Typer(help="Inspect, repeat and test webhook deliveries. Needs a running Pawgrab API.", no_args_is_help=True)
for group in (keys, webhooks):
    group.callback()(connect)
_keys = partial(call, "/keys")
_deliveries = partial(call, "/webhooks/deliveries")
_DELIVERY = typer.Argument(..., help="Delivery ID")


@keys.command()
def create(
    name: str = typer.Argument(..., help="Label that tells the keys apart"),
    scope: list[str] = typer.Option(None, "--scope", "-s", help="Endpoint group the key may use, e.g. scrape; repeatable (default: all but the admin's)"),
    allow_domain: list[str] = typer.Option(None, "--allow-domain", help="Only let the key read this domain and its subdomains; repeatable"),
    block_domain: list[str] = typer.Option(None, "--block-domain", help="Never let the key read this domain or its subdomains; repeatable"),
    rpm: int | None = typer.Option(None, "--rpm", min=1, max=100_000, help="Requests per minute (default: the server's)"),
    concurrency: int | None = typer.Option(None, "--concurrency", min=1, max=1_000, help="Requests in progress at once"),
    expires_in_days: float | None = typer.Option(None, "--expires-in-days", max=3_650, help="Days until the key stops working (default: never)"),
):
    """Create a key and print it as JSON. The key is shown only this once."""
    fields = given(
        name=name, scopes=scope, allowed_domains=allow_domain, blocked_domains=block_domain, rate_limit_rpm=rpm, max_concurrency=concurrency, expires_in_days=expires_in_days
    )
    print_json(_keys("POST", json=fields))
    errors.print("[yellow]Store the key now:[/yellow] it cannot be read back.")


@keys.command("list")
def list_keys(json_output: bool = JSON):
    """List the keys and their limits, newest first, without the keys themselves."""
    body = _keys("GET")
    rows = (
        (
            key["id"],
            key["name"],
            ", ".join(key["scopes"]) or "all",
            ", ".join([*key["allowed_domains"], *(f"not {domain}" for domain in key["blocked_domains"])]) or "any",
            key["rate_limit_rpm"],
            "expired" if key["expired"] else when(key["expires_at"]),
        )
        for key in body["keys"]
    )
    print_list(body, json_output, ("ID", "Name", "Scopes", "Domains", "RPM", "Expires"), rows)
    if not json_output:
        typer.echo(f"Scopes a key can have: {', '.join(body['available_scopes'])}")


@keys.command()
def revoke(key_id: str = typer.Argument(..., help="Key ID from `pawgrab keys list`")):
    """Revoke a key at once, cancel its running jobs and delete its browser profiles."""
    _keys("DELETE", key_id)
    typer.echo(f"Revoked {key_id}")


@webhooks.command("list")
def list_deliveries(
    job: str | None = typer.Option(None, "--job", help="Only deliveries of this job"),
    status: DeliveryStatus | None = typer.Option(None, "--status", help="Only deliveries in this state"),
    page: int = PAGE,
    limit: int = LIMIT,
    json_output: bool = JSON,
):
    """List the deliveries of the last seven days, newest first."""
    body = _deliveries("GET", job_id=job, status=status and status.value, page=page, limit=limit)
    rows = (
        (delivery["id"], delivery["target"], delivery["status"], last.get("status_code") or last.get("error"), when(delivery["created_at"]), when(delivery["next_attempt_at"]))
        for delivery in body["deliveries"]
        for last in (delivery["attempts"] or [{}])[-1:]
    )
    print_list(body, json_output, ("ID", "Target", "Status", "Last answer", "Created", "Next attempt"), rows, "deliveries")


@webhooks.command()
def show(delivery_id: str = _DELIVERY):
    """Print a delivery with its payload and attempts as JSON."""
    print_json(_deliveries("GET", delivery_id))


@webhooks.command()
def redeliver(delivery_id: str = _DELIVERY):
    """Send a delivery again now, with the same payload and ID."""
    print_json(_deliveries("POST", delivery_id, "redeliver"))


@webhooks.command()
def test(url: str = typer.Argument(..., help="Public URL of the receiver")):
    """Send a sample payload and print what the receiver answered, exiting with 1 if it did not accept it."""
    body = call("/webhooks/test", "POST", json={"url": url})
    print_json(body)
    if not body["delivered"]:
        raise typer.Exit(1)


@app.command()
def activity(
    key: str | None = typer.Option(None, "--key", help="Only requests of this key ID"),
    endpoint: str | None = typer.Option(None, "--endpoint", help="Only this route, e.g. /scrape"),
    host: str | None = typer.Option(None, "--host", help="Only requests that read this host or its subdomains"),
    status: int | None = typer.Option(None, "--status", min=100, max=599, help="Only this HTTP status"),
    only_errors: bool = typer.Option(False, "--errors", help="Only responses with status 400 and above"),
    tag: str | None = typer.Option(None, "--tag", help="Only requests sent with this X-Pawgrab-Tags label"),
    page: int = PAGE,
    limit: int = LIMIT,
    json_output: bool = JSON,
    api_url: str | None = API_URL,
):
    """List a running API's latest requests, newest first."""
    query = {"key_id": key, "endpoint": endpoint, "host": host, "status": status, "errors_only": only_errors or None, "tag": tag}
    body = call("/activity", "GET", **query, page=page, limit=limit)
    rows = (
        (when(r["timestamp"]), f"{r['method']} {r['endpoint']}", r["status"], f"{r['duration_ms']:.0f} ms", r["key_id"], ", ".join(r["target_hosts"])) for r in body["requests"]
    )
    print_list(body, json_output, ("Time", "Request", "Status", "Took", "Key", "Hosts"), rows, "requests")


@app.command()
def queue(json_output: bool = JSON, api_url: str | None = API_URL):
    """Show whether a running API has a worker, and its jobs by status."""
    body = call("/queue/status", "GET")
    if json_output:
        print_json(body)
        return
    typer.echo(f"Worker: {'running' if body['worker_running'] else 'not running'}")
    if body["waiting"] is not None:
        typer.echo(f"Waiting: {body['waiting']}")
    for kind, counts in body["jobs"].items():
        typer.echo(f"{kind}: {', '.join(f'{count} {status}' for status, count in counts.items()) or 'none'}")
