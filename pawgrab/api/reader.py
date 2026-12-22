from collections.abc import Awaitable
from typing import TypeVar

import structlog
from fastapi import APIRouter

from pawgrab.dependencies import try_browser_pool, try_proxy_pool
from pawgrab.engine.feed import fetch_feed
from pawgrab.engine.github import fetch_repo
from pawgrab.engine.platform import detect_platform
from pawgrab.engine.reddit import fetch_reddit
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.engine.transcript import fetch_transcript
from pawgrab.exceptions import PawgrabError
from pawgrab.models.reader import (
    FeedRequest,
    FeedResponse,
    GithubRequest,
    GithubResponse,
    ReadRequest,
    ReadResponse,
    RedditRequest,
    RedditResponse,
    TranscriptRequest,
    TranscriptResponse,
)
from pawgrab.utils.url_safety import SSRFError

logger = structlog.get_logger()
router = APIRouter(tags=["Reader"])
_Response = TypeVar("_Response", TranscriptResponse, FeedResponse, RedditResponse, GithubResponse)


def _ssrf_guard(exc: Exception) -> None:
    """Raise a 400 if the error is an SSRF block."""
    if isinstance(exc, SSRFError):
        raise PawgrabError.private_url() from None


async def _read(kind: str, url: str, response_model: type[_Response], data: Awaitable[dict]) -> _Response:
    """Await a platform reader, reporting a failure as success=False."""
    try:
        return response_model(success=True, **await data)
    except Exception as exc:
        _ssrf_guard(exc)
        logger.info(f"{kind}_failed", url=url, error=str(exc))
        return response_model(success=False, error=str(exc))


@router.post("/transcript", response_model=TranscriptResponse)
async def transcript(req: TranscriptRequest):
    """Extract a YouTube video's caption track as structured, timestamped segments."""
    return await _read("transcript", req.url, TranscriptResponse, fetch_transcript(req.url, languages=req.languages))


@router.post("/feed", response_model=FeedResponse)
async def feed(req: FeedRequest):
    """Parse an RSS 2.0 or Atom feed into structured items."""
    return await _read("feed", req.url, FeedResponse, fetch_feed(req.url, limit=req.limit))


@router.post("/reddit", response_model=RedditResponse)
async def reddit(req: RedditRequest):
    """Read a Reddit post (with comments) or listing via the public JSON endpoint (no login)."""
    return await _read("reddit", req.url, RedditResponse, fetch_reddit(req.url, limit=req.limit))


@router.post("/github", response_model=GithubResponse)
async def github(req: GithubRequest):
    """Read GitHub repository metadata via the public REST API (no token)."""
    return await _read("github", req.url, GithubResponse, fetch_repo(req.url))


@router.post("/read", response_model=ReadResponse)
async def read(req: ReadRequest):
    """Detect the URL's platform and use its reader: YouTube, Reddit, GitHub, feed, or a plain scrape."""
    kind = detect_platform(req.url)
    if kind == "youtube":
        sub = await transcript(TranscriptRequest(url=req.url, languages=req.languages))
        return ReadResponse(success=sub.success, kind=kind, url=req.url, transcript=sub, error=sub.error)
    if kind == "reddit":
        sub = await reddit(RedditRequest(url=req.url, limit=min(req.limit, 100)))
        return ReadResponse(success=sub.success, kind=kind, url=req.url, reddit=sub, error=sub.error)
    if kind == "github":
        sub = await github(GithubRequest(url=req.url))
        return ReadResponse(success=sub.success, kind=kind, url=req.url, github=sub, error=sub.error)
    if kind == "feed":
        sub = await feed(FeedRequest(url=req.url, limit=req.limit))
        return ReadResponse(success=sub.success, kind=kind, url=req.url, feed=sub, error=sub.error)

    try:
        scraped = await scrape_url(
            req.url,
            formats=req.formats,
            browser_pool=await try_browser_pool(),
            proxy_pool=await try_proxy_pool(),
        )
        return ReadResponse(success=True, kind=kind, url=req.url, scrape=scraped)
    except Exception as exc:
        _ssrf_guard(exc)
        logger.info("read_scrape_failed", url=req.url, error=str(exc))
        return ReadResponse(success=False, kind=kind, url=req.url, error=str(exc))
