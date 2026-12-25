from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from urllib.parse import parse_qs, unquote, urlsplit

from pawgrab.config import settings
from pawgrab.engine.sites.http import api_get, api_json, iso_time, match_path, plain, unescape
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.utils.xmlsafe import safe_fromstring

_WIKI_HOST = re.compile(r"(?:www\.)?([a-z]{2,3}(?:-[a-z]{2,10})*|simple)\.(?:m\.)?wikipedia\.org")
_HEADING = re.compile(r"^(={2,6})\s*(.+?)\s*\1\s*$", re.M)
arxiv_match = match_path(r"/(?:abs|pdf|html|format)/(?P<id>(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?)(?:\.pdf)?", "arxiv.org", "export.arxiv.org")
_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV = "{http://arxiv.org/schemas/atom}"

_STACK_HOSTS = ("stackoverflow.com", "serverfault.com", "superuser.com", "askubuntu.com", "mathoverflow.net", "stackapps.com", "stackexchange.com")
_STACK_PATH = re.compile(r"/(?:questions|q)/(\d{1,12})(?:/.*)?")

_osm_object = match_path(r"/(?P<type>node|way|relation)/(?P<id>\d{1,20})(?:/history)?", "openstreetmap.org")
_osm_search = match_path(r"/search|/ui/search\.html", "openstreetmap.org", "nominatim.openstreetmap.org")
_PLACE_TTL = 86_400
_PLACE_ENTRIES = 512
_places: OrderedDict[str, tuple[float, dict]] = OrderedDict()


def wikipedia_match(url: str) -> tuple[str, str] | None:
    """Language edition and article title of a Wikipedia URL."""
    parts = urlsplit(url)
    host = _WIKI_HOST.fullmatch((parts.hostname or "").lower())
    title = unquote(parts.path[6:]) if parts.path.startswith("/wiki/") else (parse_qs(parts.query).get("title") or [""])[0]
    title = title.strip("/ ").replace("_", " ")
    return ("en" if host[1] == "www" else host[1], title) if host and title and len(title) <= 300 and "|" not in title else None


def _sections(text: str) -> tuple[str, list[dict]]:
    """Lead and titled sections of a plain-text article."""
    parts = _HEADING.split(text)
    sections = [{"title": parts[i + 1], "level": len(parts[i]), "text": parts[i + 2].strip()} for i in range(1, len(parts) - 2, 3)]
    return parts[0].strip(), sections


async def fetch_wikipedia(url: str, limit: int) -> dict:
    """An article's text, sections and facts from the MediaWiki API."""
    language, title = wikipedia_match(url)
    data = await api_json(
        f"https://{language}.wikipedia.org/w/api.php",
        {
            "action": "query",
            "format": "json",
            "formatversion": 2,
            "redirects": 1,
            "titles": title,
            "prop": "extracts|info|pageimages|categories|coordinates|description|pageprops",
            "explaintext": 1,
            "exsectionformat": "wiki",
            "inprop": "url",
            "piprop": "original",
            "cllimit": min(limit, 500),
            "clshow": "!hidden",
            "ppprop": "wikibase_item|disambiguation",
        },
    )
    page = next(iter((data.get("query") or {}).get("pages") or []), {})
    if "pageid" not in page:
        raise PawgrabError.not_found(title, "Article")
    lead, sections = _sections(page.get("extract") or "")
    place = next(iter(page.get("coordinates") or []), None)
    props = page.get("pageprops") or {}
    return {
        "title": page["title"],
        "language": language,
        "page_id": page["pageid"],
        "revision_id": page.get("lastrevid"),
        "url": page.get("canonicalurl") or page.get("fullurl"),
        "description": page.get("description"),
        "summary": lead,
        "sections": sections,
        "image": (page.get("original") or {}).get("source"),
        "coordinates": {"latitude": place["lat"], "longitude": place["lon"]} if place else None,
        "categories": [c["title"].split(":", 1)[-1] for c in page.get("categories") or []],
        "wikidata_id": props.get("wikibase_item"),
        "is_disambiguation": "disambiguation" in props,
        "license": "CC BY-SA 4.0",
    }


def stack_match(url: str) -> tuple[str, str] | None:
    """Site and question id of a Stack Exchange question URL."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = _STACK_PATH.fullmatch(parts.path)
    known = host != "stackexchange.com" and any(host == h or host.endswith("." + h) for h in _STACK_HOSTS)
    return (host, path[1]) if known and path else None


def _stack_post(post: dict, kind: str) -> dict:
    return {
        "id": post[f"{kind}_id"],
        "score": post.get("score"),
        "author": unescape((post.get("owner") or {}).get("display_name")),
        "body_html": post.get("body"),
        "body_text": plain(post.get("body")),
        "created_at": iso_time(post.get("creation_date")),
        "edited_at": iso_time(post.get("last_edit_date")),
        "license": post.get("content_license"),
    }


async def _stack_json(path: str, params: dict) -> dict:
    """Items from the Stack Exchange API, with its own error report turned into ours."""
    data = await api_json(f"https://api.stackexchange.com/2.3{path}", {**params, "filter": "withbody"}, missing="Question", readable=(400,))
    if data.get("error_name") == "throttle_violation":
        raise PawgrabError(429, ErrorCode.RATE_LIMITED, "api.stackexchange.com is rate limiting this server")
    if data.get("error_id"):
        raise PawgrabError(502, ErrorCode.FETCH_FAILED, f"api.stackexchange.com: {data.get('error_name')}")
    return data


async def fetch_stack_question(url: str, limit: int) -> dict:
    """A question and its best answers from the Stack Exchange API."""
    site, number = stack_match(url)
    found, answers = await asyncio.gather(
        _stack_json(f"/questions/{number}", {"site": site}),
        _stack_json(f"/questions/{number}/answers", {"site": site, "order": "desc", "sort": "votes", "pagesize": min(limit, 100)}),
    )
    if not found.get("items"):
        raise PawgrabError.not_found(number, "Question")
    question = found["items"][0]
    return {
        "site": site,
        "title": unescape(question.get("title")),
        **_stack_post(question, "question"),
        "tags": question.get("tags") or [],
        "views": question.get("view_count"),
        "answer_count": question.get("answer_count"),
        "accepted_answer_id": question.get("accepted_answer_id"),
        "closed_reason": question.get("closed_reason"),
        "url": question.get("link"),
        "answers": [{**_stack_post(answer, "answer"), "accepted": answer.get("is_accepted")} for answer in answers.get("items") or []],
    }


async def fetch_arxiv(url: str, limit: int) -> dict:
    """A paper's metadata and abstract from the arXiv API."""
    number = arxiv_match(url)["id"]
    root = safe_fromstring((await api_get("https://export.arxiv.org/api/query", {"id_list": number, "max_results": 1}, missing="Paper")).decode("utf-8", "replace"))
    entry = root.find(f"{_ATOM}entry")
    if entry is None or entry.find(f"{_ATOM}published") is None:
        raise PawgrabError.not_found(number, "Paper")

    def text(path: str) -> str | None:
        return " ".join((entry.findtext(path) or "").split()) or None

    full_id = (text(f"{_ATOM}id") or "").rsplit("/abs/", 1)[-1]
    base, version = re.fullmatch(r"(.*?)(?:v(\d+))?", full_id).groups()
    primary = entry.find(f"{_ARXIV}primary_category")
    return {
        "id": base,
        "version": int(version) if version else None,
        "title": text(f"{_ATOM}title"),
        "authors": [" ".join(name.split()) for a in entry.findall(f"{_ATOM}author") if (name := a.findtext(f"{_ATOM}name"))],
        "abstract": text(f"{_ATOM}summary"),
        "published_at": text(f"{_ATOM}published"),
        "updated_at": text(f"{_ATOM}updated"),
        "primary_category": primary.get("term") if primary is not None else None,
        "categories": [c.get("term") for c in entry.findall(f"{_ATOM}category")],
        "comment": text(f"{_ARXIV}comment"),
        "journal": text(f"{_ARXIV}journal_ref"),
        "doi": text(f"{_ARXIV}doi"),
        "url": f"https://arxiv.org/abs/{full_id}",
        "pdf_url": f"https://arxiv.org/pdf/{full_id}",
    }


def place_match(url: str) -> tuple[str, dict] | None:
    """Nominatim endpoint and parameters for an OpenStreetMap object or search URL."""
    if found := _osm_object(url):
        return "lookup", {"osm_ids": f"{found['type'][0].upper()}{found['id']}"}
    query = parse_qs(urlsplit(url).query)
    words = " ".join((query.get("query") or query.get("q") or [""])[0].split())
    return ("search", {"q": words}) if _osm_search(url) and words and len(words) <= 300 else None


def _place(row: dict) -> dict:
    extra = row.get("extratags") or {}
    box = [float(edge) for edge in row.get("boundingbox") or []]
    return {
        "osm_type": row.get("osm_type"),
        "osm_id": row.get("osm_id"),
        "name": row.get("name") or None,
        "display_name": row.get("display_name"),
        "latitude": float(row["lat"]),
        "longitude": float(row["lon"]),
        "bounding_box": dict(zip(("south", "north", "west", "east"), box, strict=False)) or None,
        "category": row.get("category"),
        "type": row.get("type"),
        "address": row.get("address") or {},
        "website": extra.get("website") or extra.get("contact:website"),
        "phone": extra.get("phone") or extra.get("contact:phone"),
        "opening_hours": extra.get("opening_hours"),
        "wikidata_id": extra.get("wikidata"),
        "tags": extra,
        "url": f"https://www.openstreetmap.org/{row.get('osm_type')}/{row.get('osm_id')}",
    }


async def fetch_place(url: str, limit: int) -> dict:
    """OpenStreetMap places from Nominatim, one request a second and a day of cache as its policy asks."""
    if not settings.nominatim_url:
        raise PawgrabError(503, ErrorCode.FETCH_FAILED, "OpenStreetMap places are turned off: PAWGRAB_NOMINATIM_URL is empty")
    endpoint, params = place_match(url)
    if endpoint == "search":
        params = {**params, "limit": min(limit, 10)}
    key = f"{endpoint} {sorted(params.items())}"
    if (known := _places.get(key)) and known[0] > time.monotonic():
        return known[1]
    rows = await api_json(f"{settings.nominatim_url.rstrip('/')}/{endpoint}", {**params, "format": "jsonv2", "addressdetails": 1, "extratags": 1}, missing="Place")
    if not isinstance(rows, list) or not rows:
        raise PawgrabError.not_found(next(iter(params.values())), "Place")
    result = {"count": len(rows), "places": [_place(row) for row in rows], "attribution": "Data from OpenStreetMap contributors, ODbL 1.0, https://www.openstreetmap.org/copyright"}
    _places[key] = (time.monotonic() + _PLACE_TTL, result)
    while len(_places) > _PLACE_ENTRIES:
        _places.popitem(last=False)
    return result
