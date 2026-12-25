from __future__ import annotations

import difflib
from collections import Counter
from typing import Any

import orjson
import regex

from pawgrab.engine.diff import _clip, _diff_summary

_MISSING = object()
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))
_IDENTITY_KEYS = ("id", "sku", "url", "link", "slug", "name", "title")
_PATTERN_TIMEOUT_S = 2.0
_MAX_LINES = 10_000
_MAX_DIFF_LINES = 400
_MAX_DIFF_CHARS = 40_000
_MAX_VALUE_CHARS = 2_000
_MAX_FIELDS = 200


def clean_lines(text: str, ignore_patterns: list[str] = ()) -> str:
    """Text without ignored matches, invisible characters, blank lines and extra spaces. A pattern that is too slow raises TimeoutError."""
    text = _squeeze(_clip(text))
    for pattern in ignore_patterns:
        text = regex.sub(pattern, "", text, flags=regex.MULTILINE, timeout=_PATTERN_TIMEOUT_S)
    return _squeeze(text)


def _squeeze(text: str) -> str:
    lines = (" ".join(line.split()) for line in text.translate(_INVISIBLE).splitlines())
    return "\n".join([line for line in lines if line][:_MAX_LINES])


def _hunks(old: list[str], new: list[str]):
    return difflib.SequenceMatcher(None, old, new).get_opcodes()


def settled_text(old: str, first: str, second: str) -> str:
    """The second of two captures, keeping the old lines wherever the two captures disagree with each other."""
    if old in (first, second):
        return old
    if first == second:
        return second
    old_lines, first_lines, new_lines = old.split("\n"), first.split("\n"), second.split("\n")
    unstable = {i for tag, _, _, start, end in _hunks(first_lines, new_lines) if tag != "equal" for i in range(start, end)}
    gone_in_first = {i for tag, start, end, _, _ in _hunks(old_lines, first_lines) if tag != "equal" for i in range(start, end)}
    out: list[str] = []
    for tag, i1, i2, j1, j2 in _hunks(old_lines, new_lines):
        if tag == "equal" or (j2 > j1 and not unstable.issuperset(range(j1, j2))):
            out += new_lines[j1:j2]
        elif j2 > j1 or gone_in_first.isdisjoint(range(i1, i2)):
            out += old_lines[i1:i2]
    return "\n".join(out)


def text_change(old: str, new: str) -> dict:
    """Bounded unified diff and exact line counts."""
    added = removed = 0
    for tag, i1, i2, j1, j2 in _hunks(old.split("\n"), new.split("\n")):
        if tag != "equal":
            removed, added = removed + i2 - i1, added + j2 - j1
    lines = _diff_summary(old, new, max_lines=_MAX_DIFF_LINES + 3).splitlines()[2:]
    diff = "\n".join(line[:_MAX_VALUE_CHARS] for line in lines[:_MAX_DIFF_LINES])
    cut = len(lines) > _MAX_DIFF_LINES or len(diff) > _MAX_DIFF_CHARS or any(len(line) > _MAX_VALUE_CHARS for line in lines)
    return {"diff": diff[:_MAX_DIFF_CHARS], "added_count": added, "removed_count": removed, "truncated": cut}


def _plain(value: Any) -> Any:
    """A value written the same way however it was spaced or its numbers were typed."""
    match value:
        case dict():
            return {key: _plain(item) for key, item in value.items()}
        case list():
            return [_plain(item) for item in value]
        case str():
            return " ".join(value.split())
        case float() if value.is_integer():
            return int(value)
    return value


def _item_key(value: Any) -> bytes:
    return orjson.dumps(_plain(value), option=orjson.OPT_SORT_KEYS)


def _identity(old: list, new: list) -> str | None:
    """A field that tells the objects of both lists apart, or None."""
    items = old + new
    if not items or not all(isinstance(item, dict) for item in items):
        return None
    for key in _IDENTITY_KEYS:
        if all(isinstance(item.get(key), (str, int)) for item in items) and all(len({item[key] for item in side}) == len(side) for side in (old, new)):
            return key
    return None


def json_diff(old: Any, new: Any, path: str = "$") -> list[dict]:
    """Field-level differences; objects in a list are matched by their id or name, and the order of a list is ignored."""
    if old is _MISSING:
        return [{"path": path, "change": "added", "new": new}]
    if new is _MISSING:
        return [{"path": path, "change": "removed", "old": old}]
    if isinstance(old, dict) and isinstance(new, dict):
        return [change for key in {**old, **new} for change in json_diff(old.get(key, _MISSING), new.get(key, _MISSING), f"{path}.{key}")]
    if isinstance(old, list) and isinstance(new, list):
        if key := _identity(old, new):
            before, after = ({item[key]: item for item in side} for side in (old, new))
            names = {**before, **after}
            return [change for name in names for change in json_diff(before.get(name, _MISSING), after.get(name, _MISSING), f"{path}[{key}={name}]")]
        return _list_diff(old, new, path)
    if old == new or (isinstance(old, str) and isinstance(new, str) and old.split() == new.split()):
        return []
    return [{"path": path, "change": "modified", "old": old, "new": new}]


def _list_diff(old: list, new: list, path: str) -> list[dict]:
    """Differences of lists without identities, pairing up leftovers when each side has as many."""
    before, after = Counter(map(_item_key, old)), Counter(map(_item_key, new))
    gone, came = ([orjson.loads(raw) for raw in side.elements()] for side in (before - after, after - before))
    if len(gone) == len(came) and all(isinstance(item, dict) for item in gone + came):
        return [change for i, (a, b) in enumerate(zip(gone, came, strict=True)) for change in json_diff(a, b, f"{path}[{new.index(b) if b in new else i}]")]
    return [{"path": f"{path}[]", "change": "removed", "old": item} for item in gone] + [{"path": f"{path}[]", "change": "added", "new": item} for item in came]


def settled_data(old: Any, first: Any, second: Any) -> Any:
    """The second of two extractions, keeping old values wherever the two disagree."""
    if first is not _MISSING and second is not _MISSING and not json_diff(first, second):
        return second
    if all(isinstance(value, dict) for value in (old, first, second)):
        merged = {key: settled_data(old.get(key, _MISSING), first.get(key, _MISSING), second.get(key, _MISSING)) for key in {**old, **second}}
        return {key: value for key, value in merged.items() if value is not _MISSING}
    return second if first is second else old


def _bounded(value: Any) -> Any:
    raw = orjson.dumps(value).decode()
    return value if len(raw) <= _MAX_VALUE_CHARS else raw[:_MAX_VALUE_CHARS] + "..."


def data_change(old: Any, new: Any) -> dict:
    """Bounded field changes and exact counts."""
    found = json_diff(old, new)
    counts = Counter(change["change"] for change in found)
    fields = [{key: _bounded(value) if key in ("old", "new") else value[:500] for key, value in change.items()} for change in found[:_MAX_FIELDS]]
    return {
        "fields": fields,
        "added_count": counts["added"],
        "removed_count": counts["removed"],
        "modified_count": counts["modified"],
        "truncated": len(found) > _MAX_FIELDS,
    }
