from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import Iterator
from typing import Any
from urllib.parse import unquote, urlsplit

import structlog

from pawgrab.ai.extractor import get_provider
from pawgrab.ai.output import LLMNotConfiguredError
from pawgrab.engine.cleaner import _iter_jsonld_objects, _schema_types
from pawgrab.engine.fetcher import fetch_page
from pawgrab.engine.links import absolute_url
from pawgrab.engine.logos import Logo, collect_logos, is_home_link, pick_logo, read_manifest
from pawgrab.engine.site_profile import Site, gather_within, load_site, owner_of, parse_page, time_left
from pawgrab.engine.styleguide import build_styleguide
from pawgrab.models.brand import BrandAddress, BrandResponse, ContactDetail, SocialLink, Sourced, StyleguideResponse
from pawgrab.utils.color import parse_color
from pawgrab.utils.rate_limiter import guard_url
from pawgrab.utils.text import inline_text, visible_text
from pawgrab.utils.url_safety import host_matches, site_of

logger = structlog.get_logger()
_LOGO_BUDGET_S = 20.0
_CONTACT_BUDGET_S = 15.0
_LLM_BUDGET_S = 30.0
_LLM_TEXT_CHARS = 6_000
_MAX_CONTACTS = 10
_MAX_LINK_NODES = 100

_ORGANIZATION_TYPES = frozenset(
    "Organization Corporation LocalBusiness OnlineBusiness OnlineStore Brand NGO EducationalOrganization GovernmentOrganization NewsMediaOrganization Store".split()
)
_INDUSTRY_TYPES = frozenset(
    """AccountingService AnimalShelter AutoDealer AutoRepair Bakery BankOrCreditUnion BarOrPub BeautySalon BookStore Brewery CafeOrCoffeeShop ChildCare
    ClothingStore CollegeOrUniversity Dentist DryCleaningOrLaundry ElectronicsStore EmploymentAgency FinancialService Florist FurnitureStore GroceryStore
    HairSalon HealthClub HomeGoodsStore Hospital Hotel InsuranceAgency JewelryStore LegalService Library LodgingBusiness MedicalBusiness MedicalClinic
    MedicalOrganization MovieTheater MusicStore NewsMediaOrganization PetStore Pharmacy Physician Plumber RadioStation RealEstateAgent Resort Restaurant
    School ShoeStore SportsClub SportsOrganization TelevisionStation ToyStore TravelAgency VeterinaryCare Winery Airline""".split()
)
_TITLE_SPLIT = re.compile(r"\s+[|–\u2014·•:»-]\s+|\s*[|–\u2014•»]\s*|:\s+")
_ALT_NOISE = re.compile(r"\b(?:logo(?:type)?|home\s?page|home|icon|brand ?mark|image of|the|go to|back to)\b|[|–\u2014:-]\s*$", re.I)
_LANGUAGE = re.compile(r"^[a-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*$", re.I)
_EMAIL = re.compile(r"^[a-z0-9._%+'-]{1,64}@(?:[a-z0-9-]{1,63}\.)+[a-z]{2,24}$", re.I)
_EMAIL_IN_TEXT = re.compile(r"(?<![\w.%+-])[a-z0-9][a-z0-9._%+-]{0,63}@(?:[a-z0-9-]{1,63}\.){1,4}[a-z]{2,24}\b", re.I)
_ROLE_MAILBOX = re.compile(r"^(?:info|hello|hi|contact|support|help|sales|press|media|team|office|mail|admin|privacy|legal|security|jobs|careers|billing|kontakt|contacto)\b", re.I)
_SHARE = re.compile(r"/(?:share|sharer|intent|dialog|plugins|sharing|login|signup|oauth|embed|hashtag|search)(?:[/.?]|$)", re.I)
_PLATFORMS: dict[str, tuple[tuple[str, ...], str]] = {
    "x": (("x.com", "twitter.com"), r"/(?!i/|home)\w{1,30}"),
    "facebook": (("facebook.com", "fb.com"), r"/(?!tr/?$)[\w.-]+(?:/[\w.-]+){0,3}"),
    "instagram": (("instagram.com",), r"/(?!p/|reel/|explore/)[\w.]+"),
    "linkedin": (("linkedin.com",), r"/(?:company|school|showcase|in)/[^/]+(?:/about)?"),
    "youtube": (("youtube.com",), r"/(?:@[^/]+|(?:c|channel|user)/[^/]+|(?!watch|playlist|results|shorts|live|feed)[\w-]+)"),
    "github": (("github.com",), r"/(?!features|sponsors|topics|marketplace|about|pricing)[\w-]+"),
    "gitlab": (("gitlab.com",), r"/[\w.-]+"),
    "tiktok": (("tiktok.com",), r"/@[^/]+"),
    "pinterest": (("pinterest.com",), r"/(?!pin/)[\w-]+"),
    "threads": (("threads.net", "threads.com"), r"/@[^/]+"),
    "bluesky": (("bsky.app",), r"/profile/[^/]+"),
    "mastodon": (("mastodon.social", "mastodon.online", "fosstodon.org", "hachyderm.io", "mstdn.social"), r"/@[^/]+"),
    "discord": (("discord.gg", "discord.com", "discordapp.com"), r"/(?:invite/)?(?!channels|developers|api)[\w-]+"),
    "slack": (("slack.com",), r"/(?!help).+"),
    "telegram": (("t.me", "telegram.me"), r"/[\w+/-]+"),
    "whatsapp": (("wa.me", "whatsapp.com"), r"/[\w+/-]+"),
    "reddit": (("reddit.com",), r"/(?:r|u|user)/[^/]+"),
    "twitch": (("twitch.tv",), r"/\w+"),
    "vimeo": (("vimeo.com",), r"/(?!\d+$)[\w-]+"),
    "dribbble": (("dribbble.com",), r"/(?!shots)[\w-]+"),
    "behance": (("behance.net",), r"/(?!gallery)[\w-]+"),
    "medium": (("medium.com",), r"/@?[\w.-]+"),
    "snapchat": (("snapchat.com",), r"/add/[^/]+"),
    "spotify": (("open.spotify.com",), r"/(?:artist|show|user|playlist)/[^/]+"),
    "soundcloud": (("soundcloud.com",), r"/[\w-]+"),
    "crunchbase": (("crunchbase.com",), r"/organization/[^/]+"),
    "producthunt": (("producthunt.com",), r"/(?:products|posts|@)[^?]+"),
    "trustpilot": (("trustpilot.com",), r"/review/[^/]+"),
    "yelp": (("yelp.com",), r"/biz/[^/]+"),
    "appstore": (("apps.apple.com",), r"/.*\bid\d+"),
    "playstore": (("play.google.com",), r"/store/apps/.+"),
}
_KEY_PAGES = {
    "about": r"about(?: us)?|company|über uns|qui sommes-nous|sobre nosotros",
    "contact": r"contact(?: us| sales)?|get in touch|kontakt|contacto|contactez-nous",
    "careers": r"careers?|jobs|join us|we're hiring|karriere",
    "pricing": r"pricing|plans(?: (?:and|&) pricing)?",
    "blog": r"blog|news(?:room)?",
    "docs": r"docs|documentation|developers",
    "support": r"support|help(?: cent(?:er|re))?",
    "login": r"log ?in|sign ?in",
    "privacy": r"privacy(?: (?:policy|notice|statement))?|datenschutz(?:erklärung)?",
    "terms": r"terms(?: (?:of (?:service|use)|(?:and|&) conditions))?|legal terms|agb",
    "imprint": r"imprint|impressum|legal notice|mentions légales",
}
_ADDRESS_PARTS = {"street": "streetAddress", "city": "addressLocality", "region": "addressRegion", "postal_code": "postalCode", "country": "addressCountry"}
_INDUSTRY_PROMPT = (
    "Name the industry of the company behind this website in one to four words, such as Payments or Pet food. "
    "Return industry, and quote: a passage of 4 to 30 words copied exactly from the content that shows what the company does. "
    "Use null for both when the content does not make it clear."
)
_INDUSTRY_SCHEMA = {
    "type": "object",
    "properties": {"industry": {"type": ["string", "null"]}, "quote": {"type": ["string", "null"]}},
    "required": ["industry", "quote"],
    "additionalProperties": False,
}


def _squash(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.lower())


def _text(value: Any, limit: int = 1_000) -> str:
    """A plain string from structured data on one line, or ""."""
    value = value[0] if isinstance(value, list) and value else value
    value = value.get("@value") if isinstance(value, dict) else value
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _meta(tree, *names: str) -> tuple[str, str]:
    """The first of several meta tags that has content, and its name."""
    for name in names:
        for el in tree.xpath("//meta[(@name=$name or @property=$name) and @content]", name=name)[:1]:
            if value := " ".join(el.get("content").split()):
                return value, name
    return "", ""


def _label(site: Site) -> str:
    """The part of the host that usually carries the brand's name."""
    return _squash(owner_of(site.host).partition(".")[0])


def find_organizations(site: Site) -> list[dict]:
    """Structured data describing the site's own organization, best match first."""
    found = []
    for node in _iter_jsonld_objects(site.tree):
        nested = [node, *(node[k] for k in ("publisher", "mainEntity", "about") if isinstance(node.get(k), dict))]
        found += [(node is item, item) for item in nested if not (_ORGANIZATION_TYPES | _INDUSTRY_TYPES).isdisjoint(_schema_types(item))]

    def fit(entry: tuple[bool, dict]) -> int:
        top, item = entry
        url = _text(item.get("url"))
        own, related = bool(url) and site.is_own(absolute_url(url, site.base)), _related(_text(item.get("name")), _label(site))
        return 0 if url and not own and not related else 2 * own + 2 * related + top

    ranked = sorted(found, key=fit, reverse=True)
    return [item for top, item in ranked if fit((top, item)) >= 1][:5]


def _related(name: str, label: str) -> bool:
    """Whether a name and a domain label spell the same thing."""
    plain = _squash(name)
    initials = "".join(word[0] for word in re.findall(r"\w+", name.lower()))
    return bool(plain and label) and (label in plain or (len(plain) >= 3 and plain in label) or (len(label) >= 2 and initials == label))


def find_name(site: Site, organizations: list[dict], manifest: dict) -> Sourced | None:
    """The brand's name as the site writes it, preferring places meant for it and names that match the domain."""
    label = _label(site)
    options: list[tuple[str, str, float]] = [(_text(node.get("name"), 200), "structured data", 0.9) for node in organizations[:2]]
    options += [(_text(node.get("name"), 200), "structured data", 0.85) for node in _iter_jsonld_objects(site.tree) if "WebSite" in _schema_types(node)][:1]
    site_name, source = _meta(site.tree, "og:site_name", "application-name", "apple-mobile-web-app-title")
    options.append((site_name, source, 0.85 if source == "og:site_name" else 0.75))
    options.append((_text(manifest.get("name"), 200), "manifest", 0.7))
    options.append((_text(manifest.get("short_name"), 200), "manifest", 0.7))
    for a in site.tree.iter("a"):
        if a.get("href") and is_home_link(site, a.get("href")):
            texts = [a.get("aria-label"), a.get("title"), *(img.get("alt") for img in a.iter("img")), *(t.text for t in a.iter("title")), inline_text(a, _MAX_LINK_NODES)]
            options += [(" ".join(_ALT_NOISE.sub(" ", t[:200]).split()).strip(" -|"), "logo label", 0.45) for t in texts if t]
    title = next((" ".join((el.text or "").split()) for el in site.tree.iter("title") if el.getparent() is not None and el.getparent().tag == "head"), "")
    parts = [p for p in _TITLE_SPLIT.split(title) if p]
    options += [(p, "title", 0.4) for p in parts if _related(p, label) and len(p.split()) <= 5]
    votes = Counter(_squash(value) for value, _, _ in options if value)
    best: tuple[float, str, str] | None = None
    for value, source, confidence in options:
        if not 1 < len(value) <= 100 or value.startswith(("http://", "https://")):
            continue
        confidence += (0.08 if _related(value, label) else -0.25) + 0.05 * min(votes[_squash(value)] - 1, 3)
        if best is None or confidence > best[0]:
            best = confidence, value, source
    return Sourced(value=best[1], source=best[2], confidence=round(min(max(best[0], 0.1), 0.98), 2)) if best else None


def _first_stated(organizations: list[dict], key: str) -> str:
    return next((value for node in organizations if (value := _text(node.get(key)))), "")


def find_description(site: Site, organizations: list[dict], manifest: dict) -> Sourced | None:
    """The site's own description of itself."""
    value, source = _meta(site.tree, "description", "Description", "og:description", "twitter:description")
    if stated := _first_stated(organizations, "description"):
        if len(stated) >= 40 or not value:
            return Sourced(value=stated, source="structured data", confidence=0.9)
    if value:
        return Sourced(value=value[:1_000], source=source, confidence=0.9)
    described = _text(manifest.get("description"))
    return Sourced(value=described, source="manifest", confidence=0.7) if described else None


def find_language(site: Site) -> Sourced | None:
    """The page's declared language."""
    locale, _ = _meta(site.tree, "og:locale")
    options = [
        (site.tree.get("lang") or site.tree.get("xml:lang"), "html lang", 0.95),
        (locale, "og:locale", 0.8),
        (site.headers.get("content-language", "").split(",")[0], "Content-Language header", 0.8),
    ]
    for value, source, confidence in options:
        if value and _LANGUAGE.match(value.strip()):
            return Sourced(value=value.strip().replace("_", "-"), source=source, confidence=confidence)
    return None


def stated_industry(organizations: list[dict]) -> Sourced | None:
    """The industry named in structured data, directly or through the kind of business."""
    if value := _first_stated(organizations, "industry"):
        return Sourced(value=value[:100], source="structured data", confidence=0.95)
    for node in organizations:
        for name in sorted(_schema_types(node) & _INDUSTRY_TYPES):
            words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
            return Sourced(value=words[0] + words[1:].lower(), source=f"structured data type {name}", confidence=0.9)
    return None


async def judge_industry(site: Site, description: Sourced | None) -> Sourced | None:
    """Ask the configured LLM for the industry; the answer counts only with a quote found on the page."""
    title = next((el.text or "" for el in site.tree.iter("title")), "")
    content = " ".join(f"{title}\n{description.value if description else ''}\n{await asyncio.to_thread(visible_text, site.html)}"[: _LLM_TEXT_CHARS * 4].split())[:_LLM_TEXT_CHARS]
    reply = await get_provider().extract(content, _INDUSTRY_PROMPT, json_schema=_INDUSTRY_SCHEMA)
    industry, quote = (_text(reply.get(key), 400) for key in ("industry", "quote")) if isinstance(reply, dict) else ("", "")
    if not industry or len(industry) > 60 or len(quote.split()) < 3 or _squash(quote) not in _squash(content):
        return None
    return Sourced(value=industry, source="LLM", confidence=0.6)


def find_socials(site: Site, organizations: list[dict]) -> list[SocialLink]:
    """One profile per social network, preferring those the site states as its own."""
    label = _label(site)
    options: list[tuple[str, str, float]] = []
    for node in organizations:
        same = node.get("sameAs")
        options += [(url, "structured data", 0.95) for url in (same if isinstance(same, list) else [same])[:40] if isinstance(url, str)]
    for a in site.tree.iter("a"):
        href = (a.get("href") or "").strip()
        if href.startswith(("http://", "https://", "//")):
            framed = any(p.tag in ("footer", "header", "nav") or "footer" in f"{p.get('class') or ''} {p.get('id') or ''}".lower() for p in a.iterancestors())
            options.append((absolute_url(href, site.base), "footer or header link" if framed else "page link", 0.8 if framed else 0.4))
    best: dict[str, SocialLink] = {}
    for url, source, confidence in options:
        platform = _platform_of(url)
        if platform is None or site.is_own(url):
            continue
        path = _squash(urlsplit(url).path)
        confidence = min(confidence + (0.1 if label and len(label) > 2 and label in path else 0), 0.98)
        if platform not in best or confidence > best[platform].confidence:
            best[platform] = SocialLink(platform=platform, url=url, source=source, confidence=round(confidence, 2))
    return sorted(best.values(), key=lambda s: -s.confidence)


def _platform_of(url: str) -> str | None:
    try:
        path = urlsplit(url).path.rstrip("/")
    except ValueError:
        return None
    if _SHARE.search(url[:500]):
        return None
    for platform, (hosts, pattern) in _PLATFORMS.items():
        if host_matches(url, *hosts):
            return platform if re.fullmatch(pattern, path[:300]) or (platform == "slack" and "join" in path) else None
    return None


def _contact_nodes(organizations: list[dict]) -> Iterator[dict]:
    for node in organizations:
        yield node
        points = node.get("contactPoint")
        yield from (p for p in (points if isinstance(points, list) else [points])[:10] if isinstance(p, dict))


def find_contacts(tree, page_url: str, organizations: list[dict]) -> list[ContactDetail]:
    """Email addresses and phone numbers a page publishes."""
    host = site_of(urlsplit(page_url).hostname or "")
    found: dict[str, ContactDetail] = {}

    def add(kind: str, value: str, source: str, confidence: float) -> None:
        value = value.strip().lower() if kind == "email" else " ".join(value.split())
        digits = re.sub(r"\D", "", value)
        valid = _EMAIL.match(value) if kind == "email" else 6 <= len(digits) <= 15 and len(value) <= 40
        key = value if kind == "email" else digits[-9:]
        if kind == "email" and site_of(value.rpartition("@")[2]) != host:
            confidence -= 0.3
        if valid and (key not in found or found[key].confidence < confidence):
            found[key] = ContactDetail(kind=kind, value=value, source=source, confidence=round(confidence, 2), page_url=page_url)

    for node in _contact_nodes(organizations):
        add("email", _text(node.get("email")).removeprefix("mailto:"), "structured data", 0.95)
        add("phone", _text(node.get("telephone")), "structured data", 0.95)
    for a in tree.iter("a"):
        scheme, _, rest = (a.get("href") or "").strip().partition(":")
        if scheme.lower() == "mailto":
            for value in unquote(rest.partition("?")[0]).split(",")[:3]:
                add("email", value, "mailto link", 0.9)
        elif scheme.lower() == "tel":
            shown = inline_text(a, _MAX_LINK_NODES)
            same = re.sub(r"\D", "", shown) and re.sub(r"\D", "", shown) in re.sub(r"\D", "", rest)
            add("phone", shown if same else unquote(rest), "tel link", 0.9)
    body = tree.find(".//body")
    for value in _EMAIL_IN_TEXT.findall(inline_text(body)[:500_000] if body is not None else "")[:50]:
        if site_of(value.rpartition("@")[2].lower()) == host:
            add("email", value, "page text", 0.75 if _ROLE_MAILBOX.match(value) else 0.4)
    return sorted(found.values(), key=lambda c: -c.confidence)[:_MAX_CONTACTS]


def find_address(tree, page_url: str, organizations: list[dict]) -> BrandAddress | None:
    """A postal address the page publishes, from structured data or an address element."""
    for node in organizations:
        for place in (node, node.get("location")):
            address = place.get("address") if isinstance(place, dict) else None
            address = address[0] if isinstance(address, list) and address else address
            if isinstance(address, str) and 10 <= len(address.strip()) <= 300:
                return BrandAddress(formatted=_text(address), source="structured data", confidence=0.9, page_url=page_url)
            if isinstance(address, dict):
                parts = {name: _text(address.get(key).get("name") if isinstance(address.get(key), dict) else address.get(key), 200) or None for name, key in _ADDRESS_PARTS.items()}
                if parts["street"] or (parts["city"] and parts["country"]):
                    return _structured_address(parts, "structured data", 0.95, page_url)
    for holder in tree.xpath("//*[contains(@itemtype, 'schema.org/PostalAddress')]")[:3]:
        parts = {}
        for name, key in _ADDRESS_PARTS.items():
            el = next(iter(holder.xpath(".//*[@itemprop=$key]", key=key)), None)
            parts[name] = (" ".join((el.get("content") or inline_text(el)).split())[:200] or None) if el is not None else None
        if parts["street"]:
            return _structured_address(parts, "microdata", 0.95, page_url)
    for el in tree.iter("address"):
        text = inline_text(el)
        if any(p.tag in ("article", "blockquote") for p in el.iterancestors()):
            continue
        text = " ".join(_EMAIL_IN_TEXT.sub(" ", re.sub(r"\b(?:tel(?:ephone)?|phone|fax|e-?mail)\b[.:]?\s*[+\d() .-]*", " ", text, flags=re.I)).split())
        if 12 <= len(text) <= 250 and re.search(r"\d", text) and len(re.findall(r"[^\W\d_]{2,}", text)) >= 2:
            return BrandAddress(formatted=text, source="address element", confidence=0.6, page_url=page_url)
    return None


def _structured_address(parts: dict[str, str | None], source: str, confidence: float, page_url: str) -> BrandAddress:
    return BrandAddress(formatted=", ".join(v for v in parts.values() if v), **parts, source=source, confidence=confidence, page_url=page_url)


def find_key_pages(site: Site) -> dict[str, str]:
    """Links to the pages people look for on a company site, by kind."""
    found: dict[str, str] = {}
    for a in site.tree.iter("a"):
        href = (a.get("href") or "").strip()
        text = inline_text(a, _MAX_LINK_NODES).lower()[:60] if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")) else ""
        if not text:
            continue
        url = absolute_url(href, site.base)
        kind = next((kind for kind, pattern in _KEY_PAGES.items() if kind not in found and re.fullmatch(pattern, text)), None)
        if kind and url.startswith(("http://", "https://")) and (site.is_own(url) or kind in ("careers", "docs", "support", "blog")):
            found[kind] = url
    return found


async def _read_contact_page(site: Site, url: str, proxy_pool) -> tuple[list[ContactDetail], BrandAddress | None]:
    await guard_url(url)
    result = await fetch_page(url, wait_for_js=False, timeout=int(_CONTACT_BUDGET_S * 1000), proxy_pool=proxy_pool)
    if result.status_code != 200 or result.challenge or not result.html or not site.is_own(result.url):
        return [], None
    html, tree, _ = await asyncio.to_thread(parse_page, result.html[:2_000_000])
    page = Site(result.url, html, tree, result.url)
    organizations = find_organizations(page)
    return find_contacts(tree, result.url, organizations), find_address(tree, result.url, organizations)


async def _add_contact_pages(response: BrandResponse, site: Site, deadline: float, proxy_pool) -> None:
    """Fill in missing contact details from the site's contact pages."""
    pages = [response.links[kind] for kind in ("contact", "imprint") if kind in response.links]
    pages = [url for url in dict.fromkeys(pages) if site.is_own(url) and url.rstrip("/") != site.url.rstrip("/")]
    if not pages or (response.address and response.contacts):
        return
    found = await gather_within([_read_contact_page(site, url, proxy_pool) for url in pages], min(_CONTACT_BUDGET_S, time_left(deadline) - 1))
    for contacts, address in filter(None, found):
        known = {c.value for c in response.contacts}
        response.contacts = (response.contacts + [c for c in contacts if c.value not in known])[:_MAX_CONTACTS]
        response.address = response.address or address


async def _industry(site: Site, response: BrandResponse, organizations: list[dict], deadline: float) -> None:
    response.industry = stated_industry(organizations)
    budget = min(_LLM_BUDGET_S, time_left(deadline) - 1)
    if response.industry or budget < 3:
        return
    try:
        response.industry = await asyncio.wait_for(judge_industry(site, response.description), budget)
    except LLMNotConfiguredError:
        return
    except Exception as exc:
        logger.warning("brand_industry_failed", url=site.url, error=str(exc))
        response.warnings.append(f"Industry not judged: {type(exc).__name__}")


def _describe(site: Site, organizations: list[dict], manifest: dict, logos: list[Logo]) -> BrandResponse:
    """Everything the loaded page says about its brand."""
    theme, _ = _meta(site.tree, "theme-color")
    best = pick_logo(logos)
    styles = build_styleguide(site.facts, site.sheets, logo_colors=best.colors if best else (), theme_color=parse_color(theme))
    image, image_source = _meta(site.tree, "og:image", "og:image:url", "twitter:image")
    slogan = _first_stated(organizations, "slogan")
    return BrandResponse(
        domain=site.host,
        url=site.url,
        method=site.facts.method,
        name=find_name(site, organizations, manifest),
        description=find_description(site, organizations, manifest),
        slogan=Sourced(value=slogan, source="structured data", confidence=0.95) if slogan else None,
        language=find_language(site),
        logos=[logo.info for logo in logos],
        social_image=Sourced(value=absolute_url(image, site.base), source=image_source, confidence=0.9) if image else None,
        colors=styles["colors"],
        fonts=styles["fonts"],
        socials=find_socials(site, organizations),
        contacts=find_contacts(site.tree, site.url, organizations),
        address=find_address(site.tree, site.url, organizations),
        links=find_key_pages(site),
        warnings=site.warnings + ([] if logos else ["No logo or icon could be read"]),
    )


async def build_brand(urls: list[str], *, deadline: float, whole_site: bool, browser_pool=None, proxy_pool=None) -> BrandResponse:
    """Read a brand's public identity from its site.
    @param whole_site bool - also read the contact pages, instead of the one page given
    """
    site = await load_site(urls, deadline=deadline, browser_pool=browser_pool, proxy_pool=proxy_pool)
    organizations = await asyncio.to_thread(find_organizations, site)
    logos, manifest = await _logos_and_manifest(site, organizations, deadline)
    response = await asyncio.to_thread(_describe, site, organizations, manifest, logos)
    steps = [_industry(site, response, organizations, deadline)]
    if whole_site and time_left(deadline) > 3:
        steps.append(_add_contact_pages(response, site, deadline, proxy_pool))
    await asyncio.gather(*steps)
    return response


async def _logos_and_manifest(site: Site, organizations: list[dict], deadline: float) -> tuple[list[Logo], dict]:
    started = time.monotonic()
    budget = min(_LOGO_BUDGET_S, max(time_left(deadline) - 2, 1))
    manifest = next(iter(await gather_within([read_manifest(site)], budget / 3)), None) or {}
    return await collect_logos(site, organizations, manifest, budget=budget - (time.monotonic() - started)), manifest


async def find_logo(urls: list[str], *, kind: str | None, background: str, deadline: float, browser_pool=None, proxy_pool=None) -> tuple[Logo | None, bool]:
    """The best logo of a site for a kind and background, and whether everything that could offer a better one was read."""
    site = await load_site(urls, deadline=deadline, browser_pool=browser_pool, proxy_pool=proxy_pool)
    logos, _ = await _logos_and_manifest(site, await asyncio.to_thread(find_organizations, site), deadline)
    return pick_logo(logos, kind=kind, background=background), not site.warnings


async def read_styleguide(urls: list[str], *, deadline: float, browser_pool=None, proxy_pool=None) -> StyleguideResponse:
    """Measure the design of one page."""
    site = await load_site(urls, deadline=deadline, browser_pool=browser_pool, proxy_pool=proxy_pool)
    theme, _ = _meta(site.tree, "theme-color")
    styles = build_styleguide(site.facts, site.sheets, theme_color=parse_color(theme))
    return StyleguideResponse(domain=site.host, url=site.url, method=site.facts.method, warnings=site.warnings, **styles)
