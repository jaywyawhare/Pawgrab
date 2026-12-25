from __future__ import annotations

import asyncio
import html as html_lib
import re
from urllib.parse import quote, unquote

import structlog

from pawgrab.config import settings
from pawgrab.engine import access
from pawgrab.engine.fusion import fuse
from pawgrab.engine.highlights import best_passages
from pawgrab.engine.public_api import api_get, iso_date, keywords, snippet
from pawgrab.engine.ranking import bm25_scores
from pawgrab.engine.scholarly import doi_candidates, read_crossref, read_openalex
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.models.common import OutputFormat
from pawgrab.utils.text import tokenize
from pawgrab.utils.xmlsafe import safe_fromstring

logger = structlog.get_logger()

_OPENALEX = "https://api.openalex.org/works"
_CROSSREF = "https://api.crossref.org/works"
_ARXIV = "https://export.arxiv.org/api/query"
_EUROPE_PMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
_OPENALEX_FIELDS = "id,doi,title,ids,authorships,publication_date,primary_location,best_oa_location,cited_by_count,abstract_inverted_index"
_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV_ID = r"\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]{2})?/\d{7}"
_ARXIV_DOI = "10.48550/arxiv."
_MAX_AUTHORS = 25
_LOOKUP_TIMEOUT = 20
_FULL_TEXT_TIMEOUT_MS = 45_000


def paper_ref(value: str) -> tuple[str, str] | None:
    """Read a paper id such as arxiv:1706.03762, doi:10.1/x, pmid:1, pmcid:PMC1 or openalex:W1, or a link to a paper.
    @return tuple - its kind and bare id
    """
    raw = unquote(value.strip())
    text = re.sub(r"^(https?://)?(www\.|dx\.)?", "", raw, flags=re.I)
    if m := re.fullmatch(rf"(?:arxiv:\s*|arxiv\.org/(?:abs|pdf|html)/|(?:doi:\s*|doi\.org/)?10\.48550/arxiv\.)?({_ARXIV_ID})(?:v\d+)?(?:\.pdf)?", text, re.I):
        return "arxiv", m[1].lower()
    if m := re.fullmatch(r"(?:pmid:\s*|pubmed\.ncbi\.nlm\.nih\.gov/)(\d{1,9})/?", text, re.I):
        return "pmid", m[1]
    if m := re.fullmatch(r"(?:pmcid:\s*|pmc\.ncbi\.nlm\.nih\.gov/articles/|ncbi\.nlm\.nih\.gov/pmc/articles/)?(PMC\d{1,9})/?", text, re.I):
        return "pmcid", m[1].upper()
    if m := re.fullmatch(r"(?:openalex:\s*|openalex\.org/)?(W\d{1,12})", text, re.I):
        return "openalex", m[1].upper()
    if m := re.fullmatch(r"(?:doi:\s*|doi\.org/)?(10\.\d{4,9}/\S+)", text, re.I):
        return "doi", m[1].lower()
    if raw.startswith("http") and (found := doi_candidates(raw)):
        return "doi", found[0].lower()
    return None


def _title_key(title: str) -> str:
    return " ".join(tokenize(title))


def paper_keys(item: dict) -> list[str]:
    """Names under which two records are the same paper: any shared id, or a long title in common."""
    names = [f"{kind}:{value}".lower() for kind, value in item["ids"].items()]
    title = _title_key(item["title"])
    return [*names, f"title:{title}"] if len(title) >= 25 else names


def _plain(markup: str | None) -> str:
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", markup or "")).split())


def _paper(engine: str, title: str, ids: dict[str, str | None], abstract: str, **fields) -> dict:
    """A paper as a search result."""
    known = {kind: value for kind, value in ids.items() if value}
    if "doi" in known:
        known["doi"] = known["doi"].lower()
        if known["doi"].startswith(_ARXIV_DOI):
            known.setdefault("arxiv", known["doi"].removeprefix(_ARXIV_DOI))
    links = {
        "arxiv": "https://arxiv.org/abs/{}",
        "doi": "https://doi.org/{}",
        "pmcid": "https://pmc.ncbi.nlm.nih.gov/articles/{}/",
        "pmid": "https://pubmed.ncbi.nlm.nih.gov/{}/",
        "openalex": "https://openalex.org/{}",
    }
    kind = next((k for k in links if k in known), None)
    abstract = _plain(abstract)
    return {
        "paper_id": f"{kind}:{known[kind]}" if kind else "",
        "title": _plain(title),
        "link": links[kind].format(quote(known[kind], safe="/().;:-_")) if kind else "",
        "snippet": snippet(abstract),
        "abstract": abstract,
        "type": "paper",
        "engines": [engine],
        "ids": known,
        **fields,
        "authors": [a for a in fields.get("authors", []) if a][:_MAX_AUTHORS],
    }


def _bare(value: str | None) -> str | None:
    return value.rstrip("/").rsplit("/", 1)[-1] if value else None


def _from_openalex(work: dict) -> dict:
    ids = work.get("ids") or {}
    pmcid = _bare(ids.get("pmcid"))
    meta = read_openalex(work)
    open_copy = work.get("best_oa_location") or {}
    return _paper(
        "openalex",
        meta["title"],
        {
            "doi": (work.get("doi") or "").removeprefix("https://doi.org/"),
            "openalex": _bare(work.get("id")),
            "pmid": _bare(ids.get("pmid")),
            "pmcid": f"PMC{pmcid.upper().removeprefix('PMC')}" if pmcid else None,
        },
        meta["abstract"],
        authors=meta["authors"],
        published_at=iso_date(meta["published"]),
        source=meta["venue"],
        citation_count=work.get("cited_by_count"),
        full_text_url=open_copy.get("pdf_url") or (open_copy.get("landing_page_url") if open_copy.get("is_oa") else None),
    )


def _from_crossref(work: dict) -> dict:
    meta = read_crossref(work)
    return _paper(
        "crossref",
        meta["title"],
        {"doi": work.get("DOI")},
        meta["abstract"],
        authors=meta["authors"],
        published_at=iso_date(meta["published"]) or meta["published"],
        source=meta["venue"],
        citation_count=work.get("is-referenced-by-count"),
    )


def _from_arxiv(entry) -> dict:
    def text(tag: str) -> str:
        return " ".join((entry.findtext(_ATOM + tag) or "").split())

    arxiv_id = re.sub(r"v\d+$", "", text("id").split("/abs/")[-1])
    return _paper(
        "arxiv",
        text("title"),
        {"arxiv": arxiv_id, "doi": entry.findtext("{http://arxiv.org/schemas/atom}doi")},
        text("summary"),
        authors=[" ".join((a.findtext(f"{_ATOM}name") or "").split()) for a in entry.findall(f"{_ATOM}author")],
        published_at=iso_date(text("published")),
        source="arXiv",
        full_text_url=f"https://arxiv.org/pdf/{arxiv_id}",
    )


def _from_europe_pmc(work: dict) -> dict:
    pmcid = work.get("pmcid")
    open_access = pmcid and work.get("isOpenAccess") == "Y"
    return _paper(
        "europepmc",
        work.get("title") or "",
        {"doi": work.get("doi"), "pmid": work.get("pmid"), "pmcid": pmcid},
        work.get("abstractText") or "",
        authors=[a.strip(" .") for a in (work.get("authorString") or "").split(",")],
        published_at=iso_date(work.get("firstPublicationDate")),
        source=((work.get("journalInfo") or {}).get("journal") or {}).get("title"),
        citation_count=work.get("citedByCount"),
        full_text_url=f"{_EUROPE_PMC}/{pmcid}/fullTextXML" if open_access else None,
    )


async def _openalex(params: dict) -> list[dict]:
    data = (await api_get(_OPENALEX, {"select": _OPENALEX_FIELDS, "api_key": settings.openalex_api_key, **params})).json()
    return [_from_openalex(work) for work in data.get("results") or [] if work.get("title")]


async def search_openalex(query: str, limit: int, page: int, from_date: str | None, to_date: str | None) -> list[dict]:
    filters = [f"{name}:{day}" for name, day in (("from_publication_date", from_date), ("to_publication_date", to_date)) if day]
    words = " ".join(tokenize(query))
    return await _openalex({"filter": ",".join([f"title_and_abstract.search:{words}", *filters]), "per-page": limit, "page": page}) if words else []


async def search_crossref(query: str, limit: int, page: int, from_date: str | None, to_date: str | None) -> list[dict]:
    filters = ["type:journal-article", "type:proceedings-article", "type:posted-content"]
    filters += [f"{name}:{day}" for name, day in (("from-pub-date", from_date), ("until-pub-date", to_date)) if day]
    resp = await api_get(_CROSSREF, {"query.bibliographic": query, "rows": limit, "offset": (page - 1) * limit, "filter": ",".join(filters)})
    return [_from_crossref(work) for work in resp.json()["message"].get("items") or [] if work.get("title")]


async def search_arxiv(query: str, limit: int, page: int, from_date: str | None, to_date: str | None) -> list[dict]:
    terms = " AND ".join(f"all:{word}" for word in tokenize(" ".join(keywords(query))))
    if not terms:
        return []
    if from_date or to_date:
        start, end = (from_date or "1991-01-01").replace("-", ""), (to_date or "2100-01-01").replace("-", "")
        terms += f" AND submittedDate:[{start}0000 TO {end}2359]"
    return await _arxiv({"search_query": terms, "start": (page - 1) * limit, "max_results": limit, "sortBy": "relevance"})


async def _arxiv(params: dict) -> list[dict]:
    feed = safe_fromstring((await api_get(_ARXIV, params)).text)
    papers = [_from_arxiv(entry) for entry in feed.findall(f"{_ATOM}entry")]
    return [p for p in papers if re.fullmatch(_ARXIV_ID, p["ids"].get("arxiv", ""), re.I)]


async def search_europe_pmc(query: str, limit: int, page: int, from_date: str | None, to_date: str | None) -> list[dict]:
    if page > 1:
        return []
    terms = " ".join(tokenize(" ".join(keywords(query))))
    if from_date or to_date:
        terms += f" AND FIRST_PDATE:[{from_date or '1500-01-01'} TO {to_date or '2100-01-01'}]"
    return await _europe_pmc(terms, limit)


async def _europe_pmc(query: str, limit: int) -> list[dict]:
    data = (await api_get(f"{_EUROPE_PMC}/search", {"query": query, "format": "json", "resultType": "core", "pageSize": limit})).json()
    return [_from_europe_pmc(work) for work in (data.get("resultList") or {}).get("result") or [] if work.get("title")]


PAPER_SOURCES = {"openalex": search_openalex, "crossref": search_crossref, "arxiv": search_arxiv, "europepmc": search_europe_pmc}


async def _openalex_work(name: str) -> dict:
    """One raw OpenAlex work by its namespaced id."""
    fields = f"{_OPENALEX_FIELDS},related_works,referenced_works"
    return (await api_get(f"{_OPENALEX}/{quote(name, safe=':/')}", {"select": fields, "api_key": settings.openalex_api_key})).json()


def _openalex_name(kind: str, value: str) -> str:
    if kind == "arxiv":
        return f"doi:{_ARXIV_DOI}{value}"
    return value if kind == "openalex" else f"{kind}:{value}"


async def _crossref_work(doi: str) -> list[dict]:
    work = (await api_get(f"{_CROSSREF}/{quote(doi, safe='/')}")).json()["message"]
    return [_from_crossref(work)] if work.get("title") else []


async def find_paper(ref: tuple[str, str]) -> tuple[dict | None, dict]:
    """Look a paper up in every index that knows its kind of id.
    @return tuple - the merged record or None, and the raw OpenAlex work
    @raise RuntimeError - when no index could be reached
    """
    kind, value = ref
    europe_pmc = {"pmid": f"EXT_ID:{value} AND SRC:MED", "pmcid": f"PMCID:{value}", "doi": f'DOI:"{value}"'}
    lookups = [_openalex_work(_openalex_name(kind, value))]
    if kind == "arxiv":
        lookups.append(_arxiv({"id_list": value, "max_results": 1}))
    if kind == "doi":
        lookups.append(_crossref_work(value))
    if kind in europe_pmc:
        lookups.append(_europe_pmc(europe_pmc[kind], 1))
    found = await asyncio.gather(*(asyncio.wait_for(lookup, _LOOKUP_TIMEOUT) for lookup in lookups), return_exceptions=True)
    failed = [r for r in found if isinstance(r, BaseException)]
    work = found[0] if isinstance(found[0], dict) and found[0].get("title") else {}
    records = [*([_from_openalex(work)] if work else []), *(p for r in found[1:] if isinstance(r, list) for p in r)]
    records.sort(key=lambda p: p["ids"].get(kind) != value)
    if not records or records[0]["ids"].get(kind) != value:
        if any("HTTP 404" not in str(exc) for exc in failed):
            raise RuntimeError("paper lookup failed: " + "; ".join(str(exc) or type(exc).__name__ for exc in failed))
        return None, {}
    paper = fuse([[record] for record in records], paper_keys)[0]
    paper.pop("score")
    return paper, work


def _jats_text(el) -> str:
    """Text of an article XML element without its numeric reference marks."""
    marker = el.tag == "xref" and re.fullmatch(r"[\s\d,\u2013-]*", "".join(el.itertext()))
    parts = [] if marker else [el.text or ""]
    for child in el:
        if not marker:
            parts.append(_jats_text(child) + (" " if child.tag in ("td", "th", "p") else ""))
        parts.append(child.tail or "")
    return "".join(parts)


def _article_text(xml_text: str) -> str:
    """Headings, paragraphs and table rows of a journal article's XML body."""
    body = safe_fromstring(xml_text).find(".//body")
    if body is None:
        return ""
    in_rows = {id(p) for row in body.iter("tr") for p in row.iter("p")}
    blocks = [" ".join(_jats_text(el).split()) for el in body.iter() if el.tag in ("title", "p", "tr") and id(el) not in in_rows]
    return "\n\n".join(dict.fromkeys(b for b in blocks if b))


async def full_text(paper: dict, browser_pool: object | None = None, proxy_pool: object | None = None) -> tuple[str, str]:
    """The paper's open full text and the address it came from, or two empty strings."""
    ids = paper["ids"]
    if (pmcid := ids.get("pmcid")) and access.allows(url := f"{_EUROPE_PMC}/{quote(pmcid)}/fullTextXML"):
        try:
            text = _article_text((await api_get(url)).text)
            if text:
                return text, url
        except Exception as exc:
            logger.info("paper_xml_unavailable", paper=paper["paper_id"], error=type(exc).__name__)
    copies = [f"https://arxiv.org/pdf/{ids['arxiv']}" if ids.get("arxiv") else None, paper.get("full_text_url")]
    for url in dict.fromkeys(u for u in copies if u and "/fullTextXML" not in u):
        try:
            page = await scrape_url(url, formats=[OutputFormat.TEXT], timeout=_FULL_TEXT_TIMEOUT_MS, browser_pool=browser_pool, proxy_pool=proxy_pool, save=False)
        except Exception as exc:
            logger.info("paper_copy_unavailable", paper=paper["paper_id"], error=type(exc).__name__)
            continue
        source = page.metadata.content_source if page.metadata else None
        if page.success and page.text and not source and len(page.text) > 2 * len(paper["abstract"]) + 2000:
            return page.text, page.url
    return "", ""


async def search_in_paper(paper: dict, query: str, limit: int, browser_pool: object | None = None, proxy_pool: object | None = None) -> dict:
    """Passages of one paper that match the query, from its abstract when no full text is open."""
    text, url = await full_text(paper, browser_pool, proxy_pool)
    found = await asyncio.to_thread(best_passages, query, text or paper["abstract"], 20_000, limit)
    return {"full_text": bool(text), "full_text_url": url or paper.get("full_text_url"), "passages": [{"text": passage, "score": score} for passage, score in found]}


async def related_papers(paper: dict, work: dict, mode: str, query: str | None, limit: int) -> list[dict]:
    """Papers linked to this one: on the same subject, citing it, or cited by it, ranked by the query when given."""
    pool = 50 if query else min(limit * 2, 50)
    openalex_id = paper["ids"].get("openalex")
    lists = {"similar": "related_works", "references": "referenced_works"}
    lookups = []
    if mode == "citations" and openalex_id:
        lookups.append(_openalex({"filter": f"cites:{openalex_id}", "sort": "relevance_score:desc" if query else "cited_by_count:desc", "search": query, "per-page": pool}))
    elif linked := [_bare(name) for name in (work.get(lists.get(mode, "")) or [])[:100]]:
        lookups.append(_openalex({"filter": f"openalex_id:{'|'.join(linked)}", "sort": "cited_by_count:desc", "per-page": 100 if query else pool}))
    if mode == "similar":
        lookups.append(search_openalex(f"{paper['title']} {query or ''}".strip(), pool, 1, None, None))
    if not lookups:
        return []
    found = await asyncio.gather(*lookups, return_exceptions=True)
    rankings = [r for r in found if isinstance(r, list)]
    if not rankings:
        raise RuntimeError("related paper lookup failed: " + "; ".join(str(exc) or type(exc).__name__ for exc in found))
    own = set(paper_keys(paper))
    candidates = [p for p in fuse(rankings, paper_keys) if not own.intersection(paper_keys(p)) and access.allows(p["link"])]
    if mode == "similar" or query:
        focus = query or f"{paper['title']} {paper['abstract']}"
        lexical = rank_by_text(focus, candidates)
        candidates = fuse([lexical, candidates], paper_keys)
        if query:
            relevant = {id_ for p in lexical for id_ in paper_keys(p)}
            candidates = [p for p in candidates if relevant.intersection(paper_keys(p))]
    return candidates[:limit]


def rank_by_text(query: str, items: list[dict]) -> list[dict]:
    """The items whose title or text matches the query, best first, favoring those that match more of its words."""
    focus = " ".join(keywords(query, 60))
    terms = set(tokenize(focus))
    texts = [f"{i['title']} {i['title']} {i.get('abstract') or i['snippet']}" for i in items]
    scores = [score * len(terms.intersection(tokenize(text))) for score, text in zip(bm25_scores(focus, texts), texts, strict=True)]
    return [items[i] for i in sorted(range(len(items)), key=lambda i: -scores[i]) if scores[i] > 0]
