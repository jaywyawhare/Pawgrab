from __future__ import annotations

from functools import partial

import typer

from pawgrab.cli.common import given, read_json
from pawgrab.cli.remote import JSON, LIMIT, PAGE, call, connect, fetch, print_json, print_list, when, write
from pawgrab.models.common import OutputFormat

sessions = typer.Typer(help="Drive a browser page step by step. Needs a running Pawgrab API with a browser.", no_args_is_help=True)
profiles = typer.Typer(help="Manage saved browser logins: cookies and local storage. Needs a running Pawgrab API.", no_args_is_help=True)
for group in (sessions, profiles):
    group.callback()(connect)
_sessions = partial(call, "/browser/sessions")
_profiles = partial(call, "/browser/profiles")

_ID = typer.Argument(..., help="Session ID")
_NAME = typer.Argument(..., help="Profile name")
_FORMATS = typer.Option(None, "--format", "-f", help="How to return the page: markdown, html or text; repeatable (default: markdown)")


@sessions.command("open")
def open_session(
    url: str | None = typer.Argument(None, help="Page to open (default: a blank page)"),
    profile: str | None = typer.Option(None, "--profile", help="Saved browser profile to start from"),
    save_profile: bool = typer.Option(False, "--save-profile", help="Save cookies and local storage to --profile when the session ends"),
    ttl: int | None = typer.Option(None, "--ttl", min=30, max=86_400, help="Seconds until the session ends, up to the server's limit"),
    idle_ttl: int | None = typer.Option(None, "--idle-ttl", min=10, max=3_600, help="Seconds without a command until the session ends (default: the server's)"),
    format: list[OutputFormat] = _FORMATS,
):
    """Open a browser session and print its ID and page as JSON."""
    print_json(_sessions("POST", json=given(url=url, profile=profile, save_profile=save_profile or None, ttl=ttl, idle_ttl=idle_ttl, formats=format)))


@sessions.command("list")
def list_sessions(json_output: bool = JSON):
    """List the open sessions, newest first."""
    body = _sessions("GET")
    print_list(body, json_output, ("ID", "Page", "Profile", "Ends"), ((s["id"], s["current_url"], s["profile"], when(s["expires_at"])) for s in body["sessions"]))


@sessions.command("show")
def show_session(session_id: str = _ID):
    """Print a session's page address and expiry as JSON."""
    print_json(_sessions("GET", session_id))


@sessions.command()
def act(
    session_id: str = _ID,
    actions: str | None = typer.Argument(None, help='Actions as a JSON list or @file, e.g. \'[{"type": "click", "selector": "#next"}]\''),
    url: str | None = typer.Option(None, "--url", "-u", help="Page to open first"),
    prompt: str | None = typer.Option(None, "--prompt", help="What to do, in plain language, instead of actions. Needs a language model"),
    format: list[OutputFormat] = _FORMATS,
    timeout: int | None = typer.Option(None, "--timeout", min=1_000, max=120_000, help="Timeout in milliseconds (default: 30000)"),
):
    """Open a page, run actions or follow a prompt, then print the page as JSON."""
    if actions and prompt:
        raise typer.BadParameter("give either actions or --prompt")
    body = given(url=url, actions=read_json(actions, "ACTIONS", list), prompt=prompt, mode="ai" if prompt else None, formats=format, timeout=timeout)
    print_json(_sessions("POST", session_id, "interact", json=body))


@sessions.command()
def screenshot(session_id: str = _ID, out: str | None = typer.Option(None, "--out", "-o", help="Output path, or '-' for stdout (default: the session ID with .png)")):
    """Save a PNG screenshot of a session's page."""
    write(fetch("/browser/sessions", "GET", session_id, "screenshot").content, out or f"{session_id}.png")


@sessions.command()
def close(session_id: str = _ID):
    """End a session, saving its profile first when it was opened with --save-profile."""
    print_json(_sessions("DELETE", session_id))


@profiles.command("list")
def list_profiles(page: int = PAGE, limit: int = LIMIT, json_output: bool = JSON):
    """List saved profiles, latest saved first, without their secrets."""
    body = _profiles("GET", page=page, limit=limit)
    rows = ((p["name"], ", ".join(p["domains"]), p["cookie_count"], when(p["saved_at"]), p["description"]) for p in body["profiles"])
    print_list(body, json_output, ("Name", "Sites", "Cookies", "Saved", "Description"), rows, "profiles")


@profiles.command("show")
def show_profile(name: str = _NAME):
    """Print a profile's sites, counts and save time as JSON."""
    print_json(_profiles("GET", name))


@profiles.command("save")
def save_profile(
    name: str = _NAME,
    state: str = typer.Argument(
        ..., help='@file or JSON such as \'{"cookies": [{"name": "sid", "value": "x", "domain": "example.com"}], "local_storage": {"https://example.com": {"k": "v"}}}\''
    ),
    description: str | None = typer.Option(None, "--description", help="Note about the profile"),
):
    """Create or replace a profile from cookies and local storage you already have.

    To sign in by hand instead, use `pawgrab sessions open URL --profile NAME --save-profile`.
    """
    print_json(_profiles("PUT", name, json={**read_json(state, "STATE"), **given(description=description)}))


@profiles.command("delete")
def delete_profile(name: str = _NAME):
    """Delete a profile with its cookies and storage."""
    _profiles("DELETE", name)
    typer.echo(f"Deleted {name}")
