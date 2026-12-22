from unittest.mock import AsyncMock, patch

from pawgrab.engine.fetcher import FetchResult
from pawgrab.engine.scholarly import ScholarlyRecord, _abstract_from_inverted, doi_candidates
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.models.common import OutputFormat


def test_doi_candidates_trim_publisher_slugs():
    url = "https://pubs.acs.org/abseba/article/doi/10.1021/acsbiomaterials.6c01421/5473273/Molecular-"
    assert doi_candidates(url)[0] == "10.1021/acsbiomaterials.6c01421/5473273/Molecular-"
    assert "10.1021/acsbiomaterials.6c01421" in doi_candidates(url)
    assert doi_candidates("https://www.pnas.org/doi/abs/10.1073/pnas.2622418123?af=R") == ["10.1073/pnas.2622418123"]
    assert doi_candidates("https://example.org/index.php/journal/article/view/316") == []


def test_abstract_from_inverted_index():
    assert _abstract_from_inverted({"Neurons": [0], "plan": [1], "speech": [2]}) == "Neurons plan speech"


async def test_blocked_doi_page_returns_labelled_record():
    blocked = FetchResult("<html><title>Just a moment...</title></html>", 403, "https://www.science.org/doi/10.1126/science.aem7976")
    record = ScholarlyRecord(
        doi="10.1126/science.aem7976",
        source="crossref",
        html="<html><body><article><h1>Pinpointing planned speech</h1><p>Specific neurons plan impending speech.</p></article></body></html>",
        url="https://doi.org/10.1126/science.aem7976",
    )
    with (
        patch("pawgrab.engine.scrape_service.fetch_page", new_callable=AsyncMock, return_value=blocked),
        patch("pawgrab.engine.scholarly.fetch_record", new_callable=AsyncMock, return_value=record),
        patch("pawgrab.engine.scrape_service.guard_url", new_callable=AsyncMock),
    ):
        resp = await scrape_url(blocked.url, formats=[OutputFormat.MARKDOWN], browser_pool=None, proxy_pool=None, cache_ttl=0)
    assert "Pinpointing planned speech" in resp.markdown
    assert resp.metadata.content_source == "crossref"
    assert any("publication record" in w for w in resp.warnings)


async def test_disabled_fallback_keeps_blocked_page():
    blocked = FetchResult("<html><title>Just a moment...</title></html>", 403, "https://www.science.org/doi/10.1126/science.aem7976")
    lookup = AsyncMock()
    with (
        patch("pawgrab.engine.scrape_service.fetch_page", new_callable=AsyncMock, return_value=blocked),
        patch("pawgrab.engine.scholarly.fetch_record", lookup),
        patch("pawgrab.engine.scrape_service.guard_url", new_callable=AsyncMock),
        patch("pawgrab.engine.scrape_service.settings.scholarly_fallback", False),
    ):
        resp = await scrape_url(blocked.url, formats=[OutputFormat.MARKDOWN], browser_pool=None, proxy_pool=None, cache_ttl=0)
    lookup.assert_not_called()
    assert resp.metadata is None or resp.metadata.content_source is None
