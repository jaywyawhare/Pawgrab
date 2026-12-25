from __future__ import annotations

import html
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from pawgrab.engine.reader_http import reader_get
from pawgrab.engine.sites.social import reply_tree
from pawgrab.utils.url_safety import host_matches

_MAX_COMMENTS = 200
_MAX_DEPTH = 7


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


def _children(listing: object) -> list[dict]:
    return listing.get("data", {}).get("children", []) if isinstance(listing, dict) else []


def _comment(child: dict) -> dict | None:
    if child.get("kind") != "t1":
        return None
    d = child.get("data", {})
    return {"author": d.get("author"), "body": _unescape(d.get("body")), "score": d.get("score"), "created_utc": d.get("created_utc"), "replies": []}


def _comments(listing: dict) -> list[dict]:
    return reply_tree(_children(listing), lambda child: _children(child.get("data", {}).get("replies")), _comment, _MAX_COMMENTS, _MAX_DEPTH)


async def fetch_reddit(url: str, *, limit: int = 50) -> dict:
    """Fetch a Reddit post with comments, or a listing of posts. Raises ``ValueError`` on failure."""
    resp = await reader_get(_json_url(url, limit=limit))
    if resp.status_code != 200:
        raise ValueError(f"Reddit returned HTTP {resp.status_code}")
    payload = resp.json()
    if isinstance(payload, list) and len(payload) == 2:
        children = _children(payload[0])
        if not children:
            raise ValueError("Reddit post not found")
        return {
            "kind": "post",
            "post": _post(children[0].get("data", {})),
            "comments": _comments(payload[1]),
        }
    if isinstance(payload, dict) and payload.get("kind") == "Listing":
        posts = [_post(c.get("data", {})) for c in _children(payload) if c.get("kind") == "t3"]
        return {"kind": "listing", "posts": posts[:limit]}
    raise ValueError("unrecognized Reddit response")
