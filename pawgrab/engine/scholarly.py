from __future__ import annotations

import asyncio
import html as html_lib
import re
import time
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

import structlog
from curl_cffi.requests import AsyncSession

logger = structlog.get_logger()

_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s?#&\"'<>]+", re.I)
_UA = {"User-Agent": "Pawgrab/1.0 (scholarly metadata fallback)", "Accept": "application/json"}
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


async def _get_json(session, url: str, timeout: float) -> dict | None:
    try:
        r = await session.get(url, headers=_UA, timeout=timeout)
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


async def _crossref(session, doi: str, timeout: float) -> dict | None:
    data = await _get_json(session, f"https://api.crossref.org/works/{quote(doi, safe='/')}", timeout)
    msg = (data or {}).get("message") or {}
    title = " ".join(msg.get("title") or []).strip()
    if not title:
        return None
    date_parts = ((msg.get("published") or msg.get("issued") or {}).get("date-parts") or [[None]])[0]
    return {
        "doi": msg.get("DOI") or doi,
        "title": title,
        "authors": [" ".join(x for x in (a.get("given"), a.get("family")) if x) or a.get("name", "") for a in msg.get("author") or []][:50],
        "venue": " ".join(msg.get("container-title") or []) or msg.get("publisher"),
        "published": "-".join(str(p) for p in date_parts if p) or None,
        "abstract": re.sub(r"\s+", " ", _TAG_RE.sub(" ", msg.get("abstract") or "")).strip(),
        "subjects": msg.get("subject") or [],
    }


async def _openalex(session, doi: str, timeout: float) -> dict | None:
    data = await _get_json(session, f"https://api.openalex.org/works/doi:{quote(doi, safe='/')}", timeout)
    if not data or not data.get("title"):
        return None
    return {
        "doi": (data.get("doi") or doi).removeprefix("https://doi.org/"),
        "title": data["title"],
        "authors": [(a.get("author") or {}).get("display_name", "") for a in data.get("authorships") or []][:50],
        "venue": ((data.get("primary_location") or {}).get("source") or {}).get("display_name"),
        "published": data.get("publication_date"),
        "abstract": _abstract_from_inverted(data.get("abstract_inverted_index")),
        "subjects": [c.get("display_name") for c in (data.get("concepts") or [])[:6] if c.get("display_name")],
    }


async def fetch_record(url: str, timeout_s: float = 6.0) -> ScholarlyRecord | None:
    """Look up the publication record for a DOI-bearing URL on Crossref, then OpenAlex."""
    candidates = doi_candidates(url)
    if not candidates or timeout_s <= 0.5:
        return None
    deadline = time.monotonic() + timeout_s
    async with AsyncSession() as session:
        for doi in candidates:
            left = deadline - time.monotonic()
            if left <= 0.5:
                return None
            cr, oa = await asyncio.gather(_crossref(session, doi, left), _openalex(session, doi, left))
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
