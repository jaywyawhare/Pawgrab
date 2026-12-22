from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from urllib.parse import unquote, urlsplit

from pawgrab.utils.text import tokenize

_K1 = 1.5
_B = 0.75


def url_to_text(url: str) -> str:
    """Turn a URL's host, path and query into searchable words."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    host = parts.hostname or ""
    path = unquote(parts.path or "").replace("-", " ").replace("_", " ").replace("/", " ")
    query = unquote(parts.query or "").replace("=", " ").replace("&", " ")
    return f"{host} {path} {query}"


def bm25_scores(query: str, docs: list[str]) -> list[float]:
    """Score each doc against the query with BM25."""
    q_terms = set(tokenize(query))
    if not q_terms or not docs:
        return [0.0] * len(docs)

    tokenized = [Counter(tokenize(d)) for d in docs]
    return bm25_from_counts(q_terms, tokenized, [tf.total() for tf in tokenized])


def bm25_from_counts(q_terms: set[str], counts: list[Mapping[str, int]], doc_lens: list[int]) -> list[float]:
    """BM25 scores from each doc's query-term counts and length."""
    if not counts:
        return []
    avgdl = (sum(doc_lens) / len(doc_lens)) or 1.0
    n = len(counts)
    df = {term: sum(1 for tf in counts if term in tf) for term in q_terms}

    scores: list[float] = []
    for tf, dl in zip(counts, doc_lens, strict=True):
        score = 0.0
        for term in q_terms:
            if term not in tf:
                continue
            idf = max(0.0, math.log((n - df[term] + 0.5) / (df[term] + 0.5) + 1.0))
            freq = tf[term]
            denom = freq + _K1 * (1 - _B + _B * dl / avgdl)
            score += idf * (freq * (_K1 + 1)) / (denom or 1.0)
        scores.append(score)
    return scores


def rank_urls(
    query: str,
    urls: list[str],
    titles: list[str] | None = None,
) -> list[tuple[str, float]]:
    """Rank URLs by relevance of their words and titles to the query, best first."""
    if not urls:
        return []
    titles = titles or [""] * len(urls)
    docs = [f"{url_to_text(u)} {t or ''}" for u, t in zip(urls, titles, strict=False)]
    scores = bm25_scores(query, docs)
    return sorted(zip(urls, scores, strict=True), key=lambda p: p[1], reverse=True)


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)
