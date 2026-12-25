from __future__ import annotations

from pawgrab.utils.url_safety import host_matches

_AD_HOSTS = (
    "2mdn.net",
    "33across.com",
    "3lift.com",
    "ad-delivery.net",
    "adform.net",
    "admaven.com",
    "adroll.com",
    "adsafeprotected.com",
    "adsrvr.org",
    "adskeeper.com",
    "adsterra.com",
    "adtechus.com",
    "advertising.com",
    "bidswitch.net",
    "buysellads.com",
    "carbonads.com",
    "carbonads.net",
    "casalemedia.com",
    "connatix.com",
    "contextweb.com",
    "criteo.net",
    "demdex.net",
    "doubleclick.net",
    "doubleverify.com",
    "ezoic.net",
    "googleadservices.com",
    "googlesyndication.com",
    "gumgum.com",
    "id5-sync.com",
    "indexww.com",
    "infolinks.com",
    "liadm.com",
    "lijit.com",
    "mathtag.com",
    "media.net",
    "mediavine.com",
    "mgid.com",
    "moatads.com",
    "onetag-sys.com",
    "openx.net",
    "outbrain.com",
    "outbrainimg.com",
    "popads.net",
    "popcash.net",
    "primis.tech",
    "propellerads.com",
    "pubmatic.com",
    "pubmine.com",
    "raptive.com",
    "revcontent.com",
    "rlcdn.com",
    "rubiconproject.com",
    "servedby-buysellads.com",
    "sharethrough.com",
    "smartadserver.com",
    "sonobi.com",
    "spotxchange.com",
    "stackadapt.com",
    "taboola.com",
    "taboolasyndication.com",
    "teads.tv",
    "tribalfusion.com",
    "undertone.com",
    "yieldlove.com",
    "yieldmo.com",
    "zedo.com",
)
_AD_SLOTS_JS = """
() => {
    const slots = [
        'ins.adsbygoogle', 'amp-ad', 'amp-embed[type]', '[id^="google_ads_"]', '[id^="div-gpt-ad"]', '[data-google-query-id]', '[data-ad-slot]',
        '[data-ad-client]', '[data-ad-unit]', '.OUTBRAIN', '[id^="taboola-"]', '.trc_related_container', '#carbonads', '[aria-label="Advertisement" i]',
        'iframe[src*="doubleclick.net"]', 'iframe[src*="googlesyndication.com"]', 'iframe[title="Advertisement" i]',
    ].join(',');
    for (const el of document.querySelectorAll(slots)) {
        if (!el.matches('body, main, article') && !el.querySelector('main, article, h1')) el.remove();
    }
}
"""


def _is_page_itself(request) -> bool:
    """Whether a request opens the page being read, or belongs to a page on an ad network's own site."""
    try:
        frame = request.frame
        return (request.is_navigation_request() and frame.parent_frame is None) or host_matches(frame.page.url, *_AD_HOSTS)
    except Exception:
        return False


async def block_ad_request(route, request=None) -> None:
    """Route handler that drops requests to ad networks and leaves the rest to the other handlers."""
    if host_matches(route.request.url, *_AD_HOSTS) and not _is_page_itself(route.request):
        await route.abort()
    else:
        await route.fallback()


async def remove_ad_slots(page) -> None:
    """Remove the containers ad networks fill."""
    try:
        await page.evaluate(_AD_SLOTS_JS)
    except Exception:
        pass
