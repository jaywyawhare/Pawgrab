from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from urllib.parse import parse_qs, unquote, urlsplit

from pawgrab.engine.sites.http import api_json, iso_time, match_path, plain
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.utils.rate_limiter import guard_url

_MAX_DEPTH = 6
_HN_CONCURRENCY = 10
_HN_PAGE = 30
_HN_LISTS = {
    "": "topstories",
    "/news": "topstories",
    "/newest": "newstories",
    "/best": "beststories",
    "/ask": "askstories",
    "/show": "showstories",
    "/jobs": "jobstories",
}
_hn_path = match_path(r"(?:/\w+)?", "news.ycombinator.com")

_BSKY = "https://public.api.bsky.app/xrpc/app.bsky"
_SIGNED_IN_ONLY = "!no-unauthenticated"
bluesky_profile_match = match_path(r"/profile/(?P<actor>[\w.:-]{3,253})", "bsky.app")
bluesky_post_match = match_path(r"/profile/(?P<actor>[\w.:-]{3,253})/post/(?P<key>[\w.~:-]{1,512})", "bsky.app")
_MASTODON_PATH = re.compile(r"/(?:@[\w.-]+(?:@[\w.-]+)?|users/[\w.-]+/statuses)/(\d{1,25})/?")


def reply_tree(top: list, children: Callable[[dict], list], convert: Callable[[dict], dict | None], limit: int, depth: int = _MAX_DEPTH) -> list[dict]:
    """Nested replies filled level by level, up to a total count and depth."""
    result: list[dict] = []
    level = [(top, result)]
    for _ in range(depth):
        following = []
        for nodes, target in level:
            for node in nodes:
                if limit <= 0:
                    return result
                if (reply := convert(node)) is None:
                    continue
                limit -= 1
                target.append(reply)
                following.append((children(node), reply["replies"]))
        level = following
    return result


def hn_item_match(url: str) -> str | None:
    """Id of a Hacker News item page."""
    number = (parse_qs(urlsplit(url).query).get("id") or [""])[0]
    return number if _hn_path(url) and urlsplit(url).path.rstrip("/") == "/item" and re.fullmatch(r"\d{1,12}", number) else None


def hn_list_match(url: str) -> str | None:
    """Name of the list behind a Hacker News list page; pages after a given item cannot be read."""
    parts = urlsplit(url)
    return _HN_LISTS.get(parts.path.rstrip("/")) if _hn_path(url) and "next" not in parse_qs(parts.query) else None


async def fetch_hn_item(url: str, limit: int) -> dict:
    """A Hacker News item with its comment tree."""
    number = hn_item_match(url)
    item = await api_json(f"https://hn.algolia.com/api/v1/items/{number}", missing="Item")

    def comment(node: dict) -> dict | None:
        if not node.get("author") or not node.get("text"):
            return None
        return {"id": node["id"], "author": node["author"], "text": plain(node["text"]), "created_at": node.get("created_at"), "replies": []}

    return {
        "id": item["id"],
        "type": item.get("type"),
        "title": item.get("title"),
        "link": item.get("url"),
        "text": plain(item.get("text")),
        "author": item.get("author"),
        "score": item.get("points"),
        "created_at": item.get("created_at"),
        "parent_id": item.get("parent_id"),
        "story_id": item.get("story_id"),
        "url": f"https://news.ycombinator.com/item?id={number}",
        "comments": reply_tree(item.get("children") or [], lambda node: node.get("children") or [], comment, limit),
    }


async def fetch_hn_list(url: str, limit: int) -> dict:
    """A Hacker News list, such as the front page, from the official API."""
    name = hn_list_match(url)
    page = (parse_qs(urlsplit(url).query).get("p") or [""])[0]
    skipped = (int(page) - 1) * _HN_PAGE if re.fullmatch(r"[1-9]\d{0,2}", page) else 0
    numbers = await api_json(f"https://hacker-news.firebaseio.com/v0/{name}.json")
    gate = asyncio.Semaphore(_HN_CONCURRENCY)

    async def load(number: int) -> dict | None:
        async with gate:
            try:
                return await api_json(f"https://hacker-news.firebaseio.com/v0/item/{int(number)}.json")
            except Exception:
                return None

    rows = await asyncio.gather(*(load(number) for number in numbers[skipped : skipped + min(limit, 100)]))
    items = [
        {
            "rank": rank,
            "id": row["id"],
            "type": row.get("type"),
            "title": row.get("title"),
            "link": row.get("url"),
            "text": plain(row.get("text")),
            "author": row.get("by"),
            "score": row.get("score"),
            "comment_count": row.get("descendants"),
            "created_at": iso_time(row.get("time")),
            "url": f"https://news.ycombinator.com/item?id={row['id']}",
        }
        for rank, row in enumerate(rows, skipped + 1)
        if row and not row.get("deleted") and not row.get("dead")
    ]
    if rows and not items:
        raise PawgrabError(502, ErrorCode.FETCH_FAILED, "hacker-news.firebaseio.com did not return any items")
    return {"list": name.removesuffix("stories"), "count": len(items), "items": items}


def _signed_in_only(author: dict) -> bool:
    """Whether an account asks not to be shown to people who are not signed in."""
    return any(label.get("val") == _SIGNED_IN_ONLY and not label.get("neg") for label in author.get("labels") or [])


def _refuse_signed_in_only(author: dict) -> None:
    if _signed_in_only(author):
        raise PawgrabError(403, ErrorCode.EXTRACTION_FAILED, "This Bluesky account only shows its posts and profile to signed-in users")


async def _bluesky(method: str, params: dict, missing: str) -> dict:
    """Call the public Bluesky API, whose answer to an unknown account or post is HTTP 400."""
    try:
        return await api_json(f"{_BSKY}.{method}", params, missing=missing)
    except PawgrabError as exc:
        if exc.message.endswith("HTTP 400"):
            raise PawgrabError.not_found(next(iter(params.values())), missing) from None
        raise


def _bluesky_post(post: dict) -> dict:
    record, author, embed = post.get("record") or {}, post.get("author") or {}, post.get("embed") or {}
    media = embed.get("media") or embed
    card = media.get("external") or {}
    quoted = embed.get("record") or {}
    quoted = quoted.get("record") if isinstance(quoted.get("record"), dict) else quoted
    return {
        "uri": post.get("uri"),
        "url": f"https://bsky.app/profile/{author.get('handle')}/post/{str(post.get('uri')).rsplit('/', 1)[-1]}",
        "author": {"did": author.get("did"), "handle": author.get("handle"), "name": author.get("displayName")},
        "text": record.get("text"),
        "languages": record.get("langs") or [],
        "links": [f["uri"] for facet in record.get("facets") or [] for f in facet.get("features") or [] if f.get("uri")],
        "images": [{"url": image.get("fullsize"), "alt": image.get("alt") or None} for image in media.get("images") or []],
        "video": media.get("playlist"),
        "card": {"url": card.get("uri"), "title": card.get("title"), "description": card.get("description")} if card else None,
        "quoted_uri": quoted.get("uri"),
        "likes": post.get("likeCount"),
        "reposts": post.get("repostCount"),
        "replies_count": post.get("replyCount"),
        "quotes": post.get("quoteCount"),
        "created_at": record.get("createdAt"),
        "replies": [],
    }


async def fetch_bluesky_profile(url: str, limit: int) -> dict:
    """A Bluesky profile and its newest posts."""
    actor = bluesky_profile_match(url)["actor"]
    profile = await _bluesky("actor.getProfile", {"actor": actor}, "Profile")
    _refuse_signed_in_only(profile)
    feed = await _bluesky("feed.getAuthorFeed", {"actor": actor, "limit": min(limit, 100), "filter": "posts_no_replies"}, "Profile")
    posts = [{**_bluesky_post(row["post"]), "is_repost": "reason" in row} for row in feed.get("feed") or [] if not _signed_in_only(row["post"].get("author") or {})]
    for post in posts:
        post.pop("replies")
    return {
        "did": profile.get("did"),
        "handle": profile.get("handle"),
        "name": profile.get("displayName"),
        "description": profile.get("description"),
        "avatar": profile.get("avatar"),
        "banner": profile.get("banner"),
        "followers": profile.get("followersCount"),
        "following": profile.get("followsCount"),
        "posts_count": profile.get("postsCount"),
        "verified": (profile.get("verification") or {}).get("verifiedStatus") == "valid",
        "created_at": profile.get("createdAt"),
        "url": f"https://bsky.app/profile/{profile.get('handle')}",
        "posts": posts,
    }


async def fetch_bluesky_post(url: str, limit: int) -> dict:
    """A Bluesky post and its replies."""
    target = bluesky_post_match(url)
    data = await _bluesky("feed.getPostThread", {"uri": f"at://{target['actor']}/app.bsky.feed.post/{target['key']}", "depth": _MAX_DEPTH, "parentHeight": 0}, "Post")
    thread = data.get("thread") or {}
    if "post" not in thread:
        raise PawgrabError.not_found(url, "Post")
    _refuse_signed_in_only(thread["post"].get("author") or {})

    def reply(node: dict) -> dict | None:
        return _bluesky_post(node["post"]) if "post" in node and not _signed_in_only(node["post"].get("author") or {}) else None

    return {**_bluesky_post(thread["post"]), "replies": reply_tree(thread.get("replies") or [], lambda node: node.get("replies") or [], reply, limit)}


def mastodon_match(url: str) -> tuple[str, str] | None:
    """Server and status id of a Mastodon post; other sites can share the address pattern."""
    parts = urlsplit(url)
    path = _MASTODON_PATH.fullmatch(unquote(parts.path))
    return (f"{parts.scheme}://{parts.netloc}", path[1]) if path and parts.hostname and parts.scheme in ("http", "https") and "@" not in parts.netloc else None


def _mastodon_post(post: dict) -> dict:
    account, card = post.get("account") or {}, post.get("card") or {}
    return {
        "id": post["id"],
        "url": post.get("url") or post.get("uri"),
        "author": {
            "handle": account.get("acct"),
            "name": account.get("display_name"),
            "url": account.get("url"),
            "followers": account.get("followers_count"),
            "bot": account.get("bot"),
        },
        "text": plain(post.get("content")),
        "html": post.get("content"),
        "content_warning": post.get("spoiler_text") or None,
        "sensitive": post.get("sensitive"),
        "language": post.get("language"),
        "tags": [tag.get("name") for tag in post.get("tags") or []],
        "media": [{"type": m.get("type"), "url": m.get("url"), "alt": m.get("description")} for m in post.get("media_attachments") or []],
        "card": {"url": card.get("url"), "title": card.get("title"), "description": card.get("description")} if card else None,
        "poll": [{"title": o.get("title"), "votes": o.get("votes_count")} for o in (post.get("poll") or {}).get("options") or []] or None,
        "in_reply_to_id": post.get("in_reply_to_id"),
        "favourites": post.get("favourites_count"),
        "boosts": post.get("reblogs_count"),
        "replies_count": post.get("replies_count"),
        "created_at": post.get("created_at"),
        "edited_at": post.get("edited_at"),
        "replies": [],
    }


async def fetch_mastodon_post(url: str, limit: int) -> dict:
    """A public Mastodon post and its replies from its own server's API."""
    server, number = mastodon_match(url)
    await guard_url(url)
    api = f"{server}/api/v1/statuses/{number}"
    post = await api_json(api, missing="Post")
    if not isinstance(post, dict) or "account" not in post or "content" not in post:
        raise PawgrabError(502, ErrorCode.EXTRACTION_FAILED, f"{urlsplit(url).hostname} is not a Mastodon server")
    try:
        context = await api_json(f"{api}/context") if post.get("replies_count") else {}
    except PawgrabError:
        context = {}
    return await asyncio.to_thread(_mastodon_thread, post, context.get("descendants") or [], limit)


def _mastodon_thread(post: dict, descendants: list[dict], limit: int) -> dict:
    """A post with its descendants nested under what they answer."""
    answers: dict[str, list[dict]] = {}
    for answer in descendants:
        answers.setdefault(answer.get("in_reply_to_id"), []).append(answer)
    return {**_mastodon_post(post), "replies": reply_tree(answers.get(post["id"], []), lambda node: answers.get(node["id"], []), _mastodon_post, limit)}
