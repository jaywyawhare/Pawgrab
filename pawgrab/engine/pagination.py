from __future__ import annotations

import re
from urllib.parse import urljoin

from pawgrab.utils.text import make_soup

_NEXT_TEXT_RE = re.compile(
    r"^\s*[‹«]?\s*(?:next(?:\s+page)?|older(?:\s+posts?)?|more)\s*[›»→>]*\s*$|^\s*(?:›|»|→|>>)\s*$",
    re.IGNORECASE,
)


def find_next_url(html: str, base_url: str) -> str | None:
    """Absolute URL of the next page, or None when there is none."""
    if not html or not html.strip():
        return None
    try:
        soup = make_soup(html)
    except Exception:
        return None

    for tag_name in ("link", "a"):
        for tag in soup.find_all(tag_name):
            rel = tag.get("rel")
            rel_vals = rel if isinstance(rel, list) else [rel] if rel else []
            if any((r or "").lower() == "next" for r in rel_vals):
                href = tag.get("href")
                if href:
                    return urljoin(base_url, href)

    for a in soup.find_all("a", href=True):
        label = (a.get("aria-label") or a.get_text() or "").strip()
        if _NEXT_TEXT_RE.match(label):
            href = a["href"]
            if href and not href.startswith("#"):
                return urljoin(base_url, href)
    return None
