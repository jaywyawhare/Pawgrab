from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import orjson
import typer

from pawgrab.cli.common import errors, fail, print_table
from pawgrab.config import settings
from pawgrab.mcp import client
from pawgrab.queue.manager import TERMINAL

_POLL_S = 2.0

JSON = typer.Option(False, "--json", help="Print the response as JSON")
PAGE = typer.Option(1, "--page", min=1, help="Result page")
LIMIT = typer.Option(25, "--limit", "-n", min=1, max=100, help="Items per page")
WAIT = typer.Option(False, "--wait", help="Wait until the job ends, then print its status; exits with 1 unless it completed")


def connect(api_url: str | None = typer.Option(None, "--api-url", help="Running Pawgrab API to call (default: PAWGRAB_MCP_API_URL)")):
    if api_url:
        settings.mcp_api_url = api_url


API_URL = typer.Option(None, "--api-url", callback=connect, help="Running Pawgrab API to call (default: PAWGRAB_MCP_API_URL)")


def _failure(body: dict) -> typer.Exit:
    return fail(": ".join(part for part in (body.get("error"), body.get("details")) if part))


def fetch(base: str, method: str, *parts: str, json: dict | None = None, **query: Any) -> httpx.Response:
    """Call the API, exiting with 1 on an error."""
    response = asyncio.run(client.send(method, client.build_path(base, *parts, **query), json=json))
    if isinstance(response, dict):
        raise _failure(response)
    if response.status_code >= 400:
        raise _failure(client.read_body(response))
    return response


def call(base: str, method: str, *parts: str, json: dict | None = None, **query: Any) -> dict:
    """Call the API and return its JSON answer, exiting with 1 on an error."""
    body = client.read_body(fetch(base, method, *parts, json=json, **query))
    if body.get("code") == "bad_response":
        raise _failure(body)
    return body


def print_json(body: dict) -> None:
    typer.echo(orjson.dumps(body, option=orjson.OPT_INDENT_2).decode())


def when(timestamp: float | None) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d %H:%M UTC") if timestamp else "-"


def more(body: dict, items: str) -> None:
    """Say on stderr that a listing has another page."""
    if body["has_next"]:
        errors.print(f"[dim]{body['total']} {items} in all; --page {body['page'] + 1} shows more.[/dim]")


def print_list(body: dict, as_json: bool, columns: Iterable[str], rows: Iterable[Iterable[Any]], items: str | None = None) -> None:
    """Print a listing as JSON or as a table, saying when a listing of items has another page."""
    if as_json:
        print_json(body)
        return
    print_table(columns, rows)
    if items:
        more(body, items)


def write(data: bytes, out: str) -> None:
    """Write bytes to a file, or to stdout for '-'."""
    if out == "-":
        typer.get_binary_stream("stdout").write(data)
        return
    try:
        Path(out).write_bytes(data)
    except OSError as exc:
        raise fail(f"cannot write {out}: {exc.strerror}") from exc
    typer.echo(f"Wrote {out}", err=True)


async def _stream(path: str, out: str) -> dict | None:
    """Copy an API answer to a file as it arrives, returning the error when there is one."""
    try:
        async with httpx.AsyncClient(timeout=client.TIMEOUT) as http, http.stream("GET", client.api_url(path), headers=client.auth_headers()) as response:
            if response.status_code >= 400:
                await response.aread()
                return client.read_body(response)
            file = typer.get_binary_stream("stdout") if out == "-" else Path(out).open("wb")
            try:
                async for chunk in response.aiter_bytes():
                    file.write(chunk)
            finally:
                if out != "-":
                    file.close()
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return client.unreachable(exc)
    except OSError as exc:
        return {"error": f"cannot write {out}: {exc.strerror}"}
    return None


def download(base: str, *parts: str, out: str) -> None:
    """Save an API answer of any size to a file, or to stdout for '-'."""
    if error := asyncio.run(_stream(client.build_path(base, *parts), out)):
        raise _failure(error)
    if out != "-":
        typer.echo(f"Wrote {out}", err=True)


def finish(base: str, job_id: str, **query: Any) -> None:
    """Wait for a job to end and print it without its results, exiting with 1 unless it completed."""
    while (job := call(base, "GET", job_id, **query))["status"] not in TERMINAL:
        time.sleep(_POLL_S)
    print_job(job)
    if job["status"] != "completed":
        raise typer.Exit(1)


def print_job(job: dict) -> None:
    print_json({name: value for name, value in job.items() if name not in ("results", "page", "limit", "has_next")})
