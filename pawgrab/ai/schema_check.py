from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import regex

_MAX_CHECK_S = 2.0
SLOW = "the schema takes too long to check"


class SlowSchemaError(Exception):
    pass


def time_check() -> Callable[[], float]:
    """A function that returns the seconds left for one validation, and raises once they are used up."""
    deadline = time.monotonic() + _MAX_CHECK_S

    def left() -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise SlowSchemaError(SLOW)
        return seconds

    return left


def _matches(pattern: str, text: str, left: Callable[[], float]) -> bool:
    try:
        return regex.search(pattern, text, timeout=left(), concurrent=True) is not None
    except TimeoutError:
        raise SlowSchemaError(SLOW) from None


def schema_problem(schema: dict[str, Any]) -> str | None:
    """Why a schema is not valid JSON Schema, or None. Says nothing without ``jsonschema``."""
    try:
        from jsonschema import Draft202012Validator, FormatChecker, SchemaError
        from jsonschema.validators import validator_for
    except ModuleNotFoundError:
        return None
    formats = FormatChecker(formats=())
    formats.checks("regex", raises=regex.error)(lambda pattern: not isinstance(pattern, str) or bool(regex.compile(pattern)))
    try:
        validator_for(schema, default=Draft202012Validator).check_schema(schema, format_checker=formats)
    except SchemaError as exc:
        return f"{exc.json_path}: {exc.message[:300]}"
    except Exception as exc:
        return type(exc).__name__
    return None


def bounded_validator(schema: dict[str, Any]):
    """A jsonschema validator whose patterns and references cannot run for long, and that fetches no remote schema."""
    from jsonschema import Draft202012Validator, ValidationError
    from jsonschema.validators import extend, validator_for
    from jsonschema_specifications import REGISTRY

    base = validator_for(schema, default=Draft202012Validator)
    left = time_check()

    def _pattern(validator, pattern, instance, _schema):
        if isinstance(instance, str) and not _matches(pattern, instance, left):
            yield ValidationError(f"{instance[:200]!r} does not match {pattern!r}")

    def _pattern_properties(validator, patterns, instance, _schema):
        for pattern, subschema in patterns.items() if isinstance(instance, dict) else ():
            for key, value in instance.items():
                if _matches(pattern, key, left):
                    yield from validator.descend(value, subschema, path=key, schema_path=pattern)

    def _additional(validator, allowed, instance, within):
        for key, value in instance.items() if isinstance(instance, dict) else ():
            if key in within.get("properties", {}) or any(_matches(p, key, left) for p in within.get("patternProperties", {})):
                continue
            if allowed is False:
                yield ValidationError(f"Additional properties are not allowed ({key!r} was unexpected)")
            else:
                yield from validator.descend(value, allowed, path=key)

    def _timed(keyword):
        def check(validator, value, instance, within):
            left()
            yield from keyword(validator, value, instance, within)

        return check

    keywords = {"pattern": _pattern, "patternProperties": _pattern_properties, "additionalProperties": _additional}
    keywords |= {name: _timed(base.VALIDATORS[name]) for name in ("$ref", "$dynamicRef", "$recursiveRef") if name in base.VALIDATORS}
    if any(f"'{name}'" in repr(schema) for name in ("patternProperties", "$ref", "$dynamicRef", "$recursiveRef")):
        keywords |= {name: lambda *_: () for name in ("unevaluatedProperties", "unevaluatedItems") if name in base.VALIDATORS}
    return extend(base, keywords)(schema, registry=REGISTRY)
