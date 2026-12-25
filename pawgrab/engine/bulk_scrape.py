from __future__ import annotations

from pawgrab.engine.scrape_service import scrape_url
from pawgrab.models.scrape import ScrapeOptions
from pawgrab.utils.url_safety import is_credential_header, shares_credentials, without_credentials

ENRICH_FIELDS = ("summary", "question", "highlights")
_SEPARATE_ARGUMENTS = ("formats", "cache_ttl", "cookies")


def is_personal(options: ScrapeOptions) -> bool:
    """Whether pages are fetched with something that identifies the caller."""
    return bool(options.cookies or options.session_id or options.profile or any(is_credential_header(name) for name in options.headers or {}))


def scrape_arguments(options: ScrapeOptions, url: str, *, home: str | None = None, profile: str | None = None) -> dict:
    """Turn scrape options into scrape_url arguments, without `cookies` and `formats`.

    @param home str - site the caller's credentials are meant for; they are withheld from any other
    @param profile str - saved browser profile that replaces the session and profile of the options
    """
    arguments = {name: value for name, value in options.scrape_arguments().items() if name not in _SEPARATE_ARGUMENTS}
    if profile:
        arguments |= {"profile": profile, "session_id": None}
    if home is not None and not shares_credentials(home, url):
        arguments["session_id"] = None
        if options.headers:
            arguments["headers"] = without_credentials(options.headers)
    return arguments


async def scrape_page(url: str, options: ScrapeOptions, *, scrape=scrape_url, browser_pool: object | None = None, **arguments):
    """Scrape one page of a job, adding the LLM fields its options ask for."""
    if browser_pool is None and (options.screenshot or options.pdf or options.actions or options.requested()):
        raise RuntimeError("Browser pool unavailable: screenshot, PDF, actions and rendering options require a running browser")
    response = await scrape(url, browser_pool=browser_pool, **arguments)
    if response.success and any(getattr(options, field) for field in ENRICH_FIELDS):
        from pawgrab.api.scrape import _enrich

        await _enrich(response, options)
    return response
