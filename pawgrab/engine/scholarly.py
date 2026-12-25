from __future__ import annotations

import asyncio
import html as html_lib
import re
import time
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

import structlog

from pawgrab.engine.public_api import api_get

logger = structlog.get_logger()

_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s?#&\"'<>]+", re.I)
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class ScholarlyRecord:
    doi: str
    source: str
    html: str
    url: str


def doi_candidates(url: str) -> list[str]:
    """DOIs a URL may carry, longest first: publisher paths often append slug segments."""
    parts = urlsplit(url)
    m = _DOI_RE.search(unquote(parts.path)) or _DOI_RE.search(unquote(parts.query))
    if not m:
        return []
    doi = m.group(0).rstrip("/.,;")
    segments = doi.split("/")
    return [doi, *("/".join(segments[:n]) for n in range(len(segments) - 1, 1, -1))][:4]


def _abstract_from_inverted(index: dict | None) -> str:
    if not index:
        return ""
    slots: dict[int, str] = {}
    for word, positions in index.items():
        for p in positions:
            slots[p] = word
    return " ".join(slots[i] for i in sorted(slots))


def _render(meta: dict) -> str:
    e = html_lib.escape
    parts = [f"<article><h1>{e(meta['title'])}</h1>"]
    if meta.get("authors"):
        parts.append(f"<p>{e(', '.join(meta['authors']))}</p>")
    venue = ", ".join(x for x in (meta.get("venue"), meta.get("published")) if x)
    if venue:
        parts.append(f"<p>{e(venue)}</p>")
    parts.append(f"<p>DOI: <a href='https://doi.org/{e(meta['doi'])}'>{e(meta['doi'])}</a></p>")
    if meta.get("abstract"):
        parts.append(f"<h2>Abstract</h2><p>{e(meta['abstract'])}</p>")
    if meta.get("subjects"):
        parts.append(f"<p>Subjects: {e(', '.join(meta['subjects']))}</p>")
    parts.append("</article>")
    return "<html><body>" + "".join(parts) + "</body></html>"


async def _get_json(url: str, timeout: float) -> dict | None:
    try:
        return (await asyncio.wait_for(api_get(url), timeout)).json()
    except Exception:
        return None


def read_crossref(work: dict) -> dict:
    """Title, authors, venue, date and abstract of a Crossref work."""
    date_parts = ((work.get("published") or work.get("issued") or {}).get("date-parts") or [[None]])[0]
    return {
        "title": " ".join(work.get("title") or []).strip(),
        "authors": [" ".join(filter(None, (a.get("given"), a.get("family")))) or a.get("name") or "" for a in work.get("author") or []][:50],
        "venue": " ".join(work.get("container-title") or []) or work.get("publisher"),
        "published": "-".join(str(p) for p in date_parts if p) or None,
        "abstract": re.sub(r"\s+", " ", _TAG_RE.sub(" ", work.get("abstract") or "")).strip(),
    }


def read_openalex(work: dict) -> dict:
    """Title, authors, venue, date and abstract of an OpenAlex work."""
    return {
        "title": work.get("title") or "",
        "authors": [(a.get("author") or {}).get("display_name") or "" for a in work.get("authorships") or []][:50],
        "venue": ((work.get("primary_location") or {}).get("source") or {}).get("display_name"),
        "published": work.get("publication_date"),
        "abstract": _abstract_from_inverted(work.get("abstract_inverted_index")),
    }


async def _crossref(doi: str, timeout: float) -> dict | None:
    data = await _get_json(f"https://api.crossref.org/works/{quote(doi, safe='/')}", timeout)
    work = (data or {}).get("message") or {}
    meta = read_crossref(work)
    return {**meta, "doi": work.get("DOI") or doi, "subjects": work.get("subject") or []} if meta["title"] else None


async def _openalex(doi: str, timeout: float) -> dict | None:
    work = await _get_json(f"https://api.openalex.org/works/doi:{quote(doi, safe='/')}", timeout)
    if not work or not work.get("title"):
        return None
    subjects = [c["display_name"] for c in (work.get("concepts") or [])[:6] if c.get("display_name")]
    return {**read_openalex(work), "doi": (work.get("doi") or doi).removeprefix("https://doi.org/"), "subjects": subjects}


async def fetch_record(url: str, timeout_s: float = 6.0) -> ScholarlyRecord | None:
    """Look up the publication record for a DOI-bearing URL on Crossref, then OpenAlex."""
    candidates = doi_candidates(url)
    if not candidates or timeout_s <= 0.5:
        return None
    deadline = time.monotonic() + timeout_s
    for doi in candidates:
        left = deadline - time.monotonic()
        if left <= 0.5:
            return None
        cr, oa = await asyncio.gather(_crossref(doi, left), _openalex(doi, left))
        meta = cr or oa
        if not meta:
            continue
        if oa and not meta.get("abstract"):
            meta["abstract"] = oa.get("abstract", "")
        source = "crossref" if cr else "openalex"
        if cr and oa and not cr.get("abstract") and oa.get("abstract"):
            source = "crossref+openalex"
        logger.info("scholarly_fallback", url=url, doi=meta["doi"], source=source)
        return ScholarlyRecord(doi=meta["doi"], source=source, html=_render(meta), url=f"https://doi.org/{meta['doi']}")
    return None
