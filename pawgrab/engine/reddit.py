from __future__ import annotations

import html
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from pawgrab.engine.reader_http import reader_get
from pawgrab.utils.url_safety import host_matches

_MAX_COMMENTS = 200
_MAX_DEPTH = 6


def is_reddit(url: str) -> bool:
    return host_matches(url, "reddit.com", "redd.it")


def _json_url(url: str, *, limit: int | None = None) -> str:
    """Address of Reddit's JSON for a page.
    @param limit int - posts to ask for on a listing
    """
    parts = urlsplit(url)
    host, path, query = parts.netloc, parts.path.rstrip("/") or "/", parts.query
    if (parts.hostname or "") == "redd.it":
        host, path = "www.reddit.com", f"/comments{path}"
    if limit and "/comments/" not in path and "limit" not in parse_qs(query):
        query = "&".join(filter(None, (query, urlencode({"limit": limit}))))
    if not path.endswith(".json"):
        path = f"{path}.json"
    return urlunsplit((parts.scheme, host, path, query, ""))


def _unescape(text: str | None) -> str | None:
    """Undo the ``&``, ``<`` and ``>`` escaping in Reddit's JSON."""
    return html.unescape(text) if text else text


def _post(data: dict) -> dict:
    return {
        "id": data.get("id"),
        "title": _unescape(data.get("title")),
        "author": data.get("author"),
        "subreddit": data.get("subreddit"),
        "selftext": _unescape(data.get("selftext")) or None,
        "url": _unescape(data.get("url")),
        "permalink": f"https://www.reddit.com{data.get('permalink', '')}" if data.get("permalink") else None,
        "score": data.get("score"),
        "upvote_ratio": data.get("upvote_ratio"),
        "num_comments": data.get("num_comments"),
        "created_utc": data.get("created_utc"),
        "flair": _unescape(data.get("link_flair_text")),
        "over_18": data.get("over_18"),
    }


def _comments(listing: dict) -> list[dict]:
    """The comment tree as nested dicts, filled level by level up to the comment and depth caps."""
    top: list[dict] = []
    remaining = _MAX_COMMENTS
    level = [(listing, top)]
    for _ in range(_MAX_DEPTH + 1):
        following = []
        for replies, siblings in level:
            for child in replies.get("data", {}).get("children", []):
                if child.get("kind") != "t1":
                    continue
                if not remaining:
                    return top
                remaining -= 1
                d = child.get("data", {})
                node = {
                    "author": d.get("author"),
                    "body": _unescape(d.get("body")),
                    "score": d.get("score"),
                    "created_utc": d.get("created_utc"),
                    "replies": [],
                }
                siblings.append(node)
                if isinstance(d.get("replies"), dict):
                    following.append((d["replies"], node["replies"]))
        level = following
    return top


async def fetch_reddit(url: str, *, limit: int = 50) -> dict:
    """Fetch a Reddit post with comments, or a listing of posts. Raises ``ValueError`` on failure."""
    resp = await reader_get(_json_url(url, limit=limit))
    if resp.status_code != 200:
        raise ValueError(f"Reddit returned HTTP {resp.status_code}")
    payload = resp.json()
    if isinstance(payload, list) and len(payload) == 2:
        children = payload[0].get("data", {}).get("children", [])
        if not children:
            raise ValueError("Reddit post not found")
        return {
            "kind": "post",
            "post": _post(children[0].get("data", {})),
            "comments": _comments(payload[1]),
        }
    if isinstance(payload, dict) and payload.get("kind") == "Listing":
        posts = [_post(c.get("data", {})) for c in payload.get("data", {}).get("children", []) if c.get("kind") == "t3"]
        return {"kind": "listing", "posts": posts[:limit]}
    raise ValueError("unrecognized Reddit response")
