from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable, Iterable
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any, TypeVar, get_args

import orjson
import structlog
import typer
from pydantic import BaseModel, ValidationError
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from pawgrab.models.common import OutputFormat

console = Console()
errors = Console(stderr=True)
_Result = TypeVar("_Result")
_Model = TypeVar("_Model", bound=BaseModel)


def fail(message: str, code: int = 1) -> typer.Exit:
    """Print an error to stderr and return the exit to raise."""
    errors.print("[red]Error:[/red]", escape(message))
    return typer.Exit(code)


def _message(exc: Exception) -> str:
    return ": ".join(part for part in (str(exc), getattr(exc, "details", None)) if part) or type(exc).__name__


def run(work: Callable[[], Awaitable[_Result]]) -> _Result:
    """Run a command's work and release its resources, exiting with 1 on any failure."""
    from pawgrab.dependencies import shutdown_browser_pool, shutdown_proxy_pool
    from pawgrab.engine.fetcher import close_sessions
    from pawgrab.queue.manager import close_redis

    async def released() -> _Result:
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
        return asyncio.run(released())
    except KeyboardInterrupt:
        errors.print("\n[dim]Interrupted[/dim]")
        raise typer.Exit(1) from None
    except Exception as exc:
        raise fail(_message(exc)) from exc


def _problem(error: Any) -> str:
    field, message = ".".join(map(str, error["loc"])), error["msg"].removeprefix("Value error, ")
    return f"{field}: {message}" if field else message


def build(model: type[_Model], **fields: Any) -> _Model:
    """Build a request from the options that were given, reporting invalid ones as a usage error."""
    try:
        return model(**{name: value.value if isinstance(value, Enum) else value for name, value in given(**fields).items()})
    except ValidationError as exc:
        raise typer.BadParameter("; ".join(map(_problem, exc.errors()))) from None


def _literals(annotation: Any) -> list[str]:
    return [value for arg in get_args(annotation) for value in ([arg] if isinstance(arg, str) else _literals(arg))]


def choices(model: type[BaseModel], field: str) -> type[StrEnum]:
    """The values a request field accepts, as an enum for a command option."""
    return StrEnum(field, {value: value for value in _literals(model.model_fields[field].annotation)})


def read_json(value: str | None, option: str, kind: type = dict) -> Any:
    """Read a JSON object, or a list with kind=list, given on the command line or, as @path, in a file."""
    if value is None:
        return None
    try:
        parsed = orjson.loads(Path(value[1:]).read_bytes() if value.startswith("@") else value)
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(f"{option} is not readable JSON: {exc}") from None
    if not isinstance(parsed, kind):
        raise typer.BadParameter(f"{option} must be a JSON {'list' if kind is list else 'object'}")
    return parsed


def given(**fields: Any) -> dict[str, Any]:
    """The fields that have a value, for a request body that leaves the rest to the server."""
    return {name: value for name, value in fields.items() if value is not None and value != []}


def print_table(columns: Iterable[str], rows: Iterable[Iterable[Any]]) -> None:
    """Print rows of plain values, never breaking the first column, which holds the ID."""
    table = Table()
    for number, column in enumerate(columns):
        table.add_column(column, overflow="fold", no_wrap=number == 0)
    for row in rows:
        table.add_row(*("-" if cell in (None, "") else escape(str(cell)) for cell in row))
    console.print(table)


def content_field(format: OutputFormat) -> str:
    """The response field that holds a page's content in a format."""
    return f"{format.value}_data" if format in (OutputFormat.JSON, OutputFormat.CSV, OutputFormat.XML) else format.value


def print_content(response: BaseModel, format: OutputFormat) -> None:
    """Print a page's content unchanged."""
    content = getattr(response, content_field(format), None)
    typer.echo(orjson.dumps(content, option=orjson.OPT_INDENT_2).decode() if format is OutputFormat.JSON else content or "")


def emit(response: BaseModel) -> None:
    """Print a response as JSON without its empty fields, exiting with 1 when it reports a failure."""
    typer.echo(response.model_dump_json(indent=2, exclude_none=True))
    if not getattr(response, "success", True):
        raise fail(getattr(response, "error", None) or "the request failed")
