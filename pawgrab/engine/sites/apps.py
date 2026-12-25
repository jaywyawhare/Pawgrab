from __future__ import annotations

import re
from urllib.parse import parse_qs, urlencode, urlsplit

from pawgrab.engine.fetcher import fetch_page
from pawgrab.engine.product_state import load_json
from pawgrab.engine.sites.http import api_json, match_path
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.utils.rate_limiter import guard_url
from pawgrab.utils.text import element_text, make_soup

appstore_match = match_path(r"(?:/(?P<country>[a-z]{2}))?/app(?:/[^/]+)?/id(?P<id>\d{1,15})", "apps.apple.com", "itunes.apple.com")
_play_path = match_path(r"/store/apps/details", "play.google.com")
_PACKAGE = re.compile(r"[A-Za-z][\w.]{1,200}")
_LOCALE = re.compile(r"[A-Za-z]{2,3}(?:[-_][A-Za-z]{2,4})?")
_REVIEW_PAGE = 50
_REVIEW_PAGES = 10


def appstore_reviews_match(url: str) -> re.Match | None:
    """App Store address that asks for the app's reviews."""
    return appstore_match(url) if "reviews" in parse_qs(urlsplit(url).query).get("see-all", []) else None


async def _lookup(number: str, country: str) -> dict:
    """Apple's record of an app in one storefront."""
    data = await api_json("https://itunes.apple.com/lookup", {"id": number, "country": country, "entity": "software"}, missing="App")
    app = next((a for a in data.get("results") or [] if str(a.get("trackId")) == number), None)
    if app is None:
        raise PawgrabError.not_found(f"{number} in storefront {country}", "App")
    return app


async def fetch_appstore_app(url: str, limit: int) -> dict:
    """An app from Apple's lookup service, for the storefront country in the URL."""
    target = appstore_match(url)
    country = target["country"] or "us"
    app = await _lookup(target["id"], country)
    return {
        "id": target["id"],
        "bundle_id": app.get("bundleId"),
        "country": country,
        "name": app.get("trackName"),
        "developer": app.get("artistName"),
        "seller": app.get("sellerName"),
        "developer_url": app.get("artistViewUrl"),
        "website": app.get("sellerUrl"),
        "description": app.get("description"),
        "price": app.get("price"),
        "currency": app.get("currency"),
        "rating": app.get("averageUserRating"),
        "rating_count": app.get("userRatingCount"),
        "version": app.get("version"),
        "release_notes": app.get("releaseNotes"),
        "released_at": app.get("releaseDate"),
        "updated_at": app.get("currentVersionReleaseDate"),
        "category": app.get("primaryGenreName"),
        "categories": app.get("genres") or [],
        "age_rating": app.get("trackContentRating"),
        "minimum_os": app.get("minimumOsVersion"),
        "size_bytes": int(size) if str(size := app.get("fileSizeBytes")).isdigit() else None,
        "languages": app.get("languageCodesISO2A") or [],
        "icon": app.get("artworkUrl512"),
        "screenshots": (app.get("screenshotUrls") or []) + (app.get("ipadScreenshotUrls") or []),
        "url": app.get("trackViewUrl"),
    }


async def fetch_appstore_reviews(url: str, limit: int) -> dict:
    """The newest reviews of an app in one storefront, from Apple's customer review feed."""
    target = appstore_match(url)
    country = target["country"] or "us"
    reviews: list[dict] = []
    for page in range(1, min(_REVIEW_PAGES, -(-limit // _REVIEW_PAGE)) + 1):
        feed = await api_json(f"https://itunes.apple.com/{country}/rss/customerreviews/page={page}/id={target['id']}/sortby=mostrecent/json", missing="App")
        entries = (feed.get("feed") or {}).get("entry") or []
        entries = [e for e in (entries if isinstance(entries, list) else [entries]) if "im:rating" in e]
        for entry in entries:
            field = {key: value.get("label") for key, value in entry.items() if isinstance(value, dict)}
            reviews.append(
                {
                    "id": field.get("id"),
                    "rating": int(field["im:rating"]),
                    "title": field.get("title"),
                    "text": field.get("content"),
                    "author": ((entry.get("author") or {}).get("name") or {}).get("label"),
                    "version": field.get("im:version"),
                    "helpful_votes": int(field.get("im:voteSum") or 0),
                    "updated_at": field.get("updated"),
                }
            )
        if len(entries) < _REVIEW_PAGE:
            break
    if not reviews:
        await _lookup(target["id"], country)
    return {"id": target["id"], "country": country, "count": len(reviews[:limit]), "reviews": reviews[:limit]}


def play_match(url: str) -> dict | None:
    """Package name, language and country of a Google Play app page."""
    if not _play_path(url):
        return None
    query = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
    if not _PACKAGE.fullmatch(query.get("id", "")):
        return None
    return {"id": query["id"], **{key: query[key] if _LOCALE.fullmatch(query.get(key, "")) else default for key, default in (("hl", "en"), ("gl", "us"))}}


async def fetch_play_app(url: str, limit: int) -> dict:
    """An app from its Google Play page."""
    target = play_match(url)
    page_url = f"https://play.google.com/store/apps/details?{urlencode(target)}"
    await guard_url(page_url)
    page = await fetch_page(page_url, wait_for_js=False, timeout=20_000)
    if page.status_code == 404:
        raise PawgrabError.not_found(target["id"], "App")
    if page.status_code != 200:
        raise PawgrabError(502, ErrorCode.FETCH_FAILED, f"play.google.com returned HTTP {page.status_code}")
    return read_play_app(page.html, target)


def read_play_app(html: str, target: dict) -> dict:
    """Fields of a Google Play page: its JSON-LD, plus the labelled facts shown beside it."""
    soup = make_soup(html)
    app = next((d for s in soup.select('script[type="application/ld+json"]') if isinstance(d := load_json(s.string or ""), dict) and d.get("@type") == "SoftwareApplication"), None)
    if app is None:
        raise PawgrabError(502, ErrorCode.EXTRACTION_FAILED, "The Google Play page did not have the expected app data")
    rating, offers = app.get("aggregateRating") or {}, app.get("offers") or [{}]
    offer = offers[0] if isinstance(offers, list) else offers

    def beside(label: str, *, before: bool = False) -> str | None:
        node = soup.find(lambda el: el.name == "div" and not el.find(True) and el.get_text(strip=True) == label)
        value = node and (node.find_previous_sibling() if before else node.find_next_sibling())
        return element_text(value) if value else None

    notes = {element_text(el) for el in soup.select("div > span") if el.get_text(strip=True) in ("Contains ads", "In-app purchases")}
    english = target["hl"].lower().startswith("en")
    description = soup.select_one('[data-g-id="description"]')
    changes = soup.select_one('[itemprop="description"]:not(meta):not([data-g-id])')
    price = str(offer.get("price") or "")
    pictures = [img["src"] for img in soup.select('img[itemprop="image"][src]') if re.search(r"=w\d{3}", img["src"])]
    return {
        "id": target["id"],
        "country": target["gl"],
        "language": target["hl"],
        "name": app.get("name"),
        "developer": (app.get("author") or {}).get("name"),
        "website": (app.get("author") or {}).get("url"),
        "summary": app.get("description"),
        "description": description.get_text("\n", strip=True) if description else None,
        "price": float(price) if re.fullmatch(r"\d+(?:\.\d+)?", price) else None,
        "currency": offer.get("priceCurrency"),
        "rating": round(float(rating["ratingValue"]), 3) if rating.get("ratingValue") else None,
        "rating_count": int(rating["ratingCount"]) if rating.get("ratingCount") else None,
        "category": app.get("applicationCategory"),
        "content_rating": app.get("contentRating"),
        "downloads": beside("Downloads", before=True) if english else None,
        "updated_at": beside("Updated on") if english else None,
        "contains_ads": "Contains ads" in notes if english else None,
        "in_app_purchases": "In-app purchases" in notes if english else None,
        "release_notes": changes.get_text("\n", strip=True) if changes else None,
        "icon": app.get("image"),
        "screenshots": list(dict.fromkeys(src for src in pictures if src.split("=")[0] != app.get("image"))),
        "url": f"https://play.google.com/store/apps/details?id={target['id']}",
    }
