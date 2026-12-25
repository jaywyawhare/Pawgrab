from __future__ import annotations

from collections.abc import Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit

from pawgrab.utils.url_safety import host_matches

_RRF_K = 60
_SITE_LIMIT = 8
_TRACKING = frozenset({"gclid", "fbclid", "msclkid", "yclid", "dclid", "igshid", "mc_cid", "mc_eid", "ref_src", "cmpid"})
_LISTS = ("engines", "queries")


def canonical_url(url: str) -> str:
    """A key that is the same for the variants of one address."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return url
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() not in _TRACKING and not k.lower().startswith("utm_")])
    where = host.removeprefix("www.") + (f":{port}" if port not in (None, 80, 443) else "")
    return f"{where}{parts.path.rstrip('/')}" + (f"?{query}" if query else "")


def merge_items(base: dict, other: dict) -> None:
    """Fill gaps in *base* from another record of the same thing."""
    for key, value in other.items():
        current = base.get(key)
        if key in _LISTS:
            base[key] = sorted({*(current or []), *(value or [])}) if key == "engines" else list(dict.fromkeys([*(current or []), *(value or [])]))
        elif isinstance(current, dict) and isinstance(value, dict):
            base[key] = {**value, **current}
        elif key in ("snippet", "abstract") and len(value or "") > len(current or ""):
            base[key] = value
        elif current in (None, "", []) and value not in (None, "", []):
            base[key] = value


def fuse(rankings: list[list[dict]], keys: Callable[[dict], list[str]]) -> list[dict]:
    """Merge ranked lists by reciprocal rank fusion, joining records that share any key."""
    merged: dict[int, dict] = {}
    scores: dict[int, float] = {}
    owner: dict[str, int] = {}
    for ranking in rankings:
        counted: set[int] = set()
        for rank, item in enumerate(ranking, 1):
            names = keys(item)
            slot = next((owner[name] for name in names if name in owner), None)
            if slot is None:
                slot = len(merged)
                merged[slot], scores[slot] = dict(item), 0.0
            else:
                merge_items(merged[slot], item)
            for name in names:
                owner.setdefault(name, slot)
            if slot not in counted:
                counted.add(slot)
                scores[slot] += 1 / (_RRF_K + rank)
    order = sorted(merged, key=lambda slot: -scores[slot])
    return [{**merged[slot], "score": round(scores[slot], 5)} for slot in order]


def clean_domains(domains: list[str] | None) -> list[str]:
    """Bare lowercase host names from what a caller typed as domains."""
    hosts = []
    for domain in domains or []:
        parts = domain.strip().lower().split("//")[-1].split()
        host = parts[0].split("/")[0].removeprefix("*.").removeprefix("www.").strip(".") if parts else ""
        if host:
            hosts.append(host)
    return list(dict.fromkeys(hosts))


def domain_allowed(url: str, include: list[str] | None, exclude: list[str] | None) -> bool:
    """Whether a URL is well formed and passes the domain lists, which also cover subdomains."""
    try:
        urlsplit(url)
    except ValueError:
        return False
    included, excluded = clean_domains(include), clean_domains(exclude)
    return not host_matches(url, *excluded) and (not included or host_matches(url, *included))


async def scoped_search(run: Callable[..., Awaitable[dict]], query: str, *, num_results: int, include: list[str] | None = None, exclude: list[str] | None = None, **params) -> dict:
    """Web search kept to some domains, asking the engine for them so enough results are left after filtering."""
    if not include and not exclude:
        return await run(query, num_results=num_results, **params)
    included, excluded = clean_domains(include), clean_domains(exclude)
    sites = " OR ".join(f"site:{d}" for d in included[:_SITE_LIMIT])
    scope = f" ({sites})" if len(included) > 1 else f" {sites}" if included else ""
    scope += "".join(f" -site:{d}" for d in excluded[:_SITE_LIMIT])
    wanted = min(num_results * 3, 30)
    attempts = [query + scope]
    if included:
        attempts.append(f"{query} {' '.join(included[:3])}")
    for attempt in attempts:
        serp = await run(attempt, num_results=wanted, **params)
        kept = [r for r in serp["results"] if domain_allowed(r.get("link", ""), included, excluded)]
        if kept:
            break
    return {**serp, "results": kept[:num_results]}
