from __future__ import annotations

import re
from urllib.parse import parse_qsl, unquote, urlencode, urlparse

_TRACKING_PARAM_RE = re.compile(r"^(?:utm_.+|gclid|fbclid|msclkid|mc_cid|mc_eid|igshid|yclid)$", re.IGNORECASE)
_SESSION_PARAM_RE = re.compile(r"^(?:sid|session_?id|phpsessid|jsessionid|aspsessionid\w*)$", re.IGNORECASE)
_INDEX_FILE_RE = re.compile(r"/(?:index|default)\.(?:html?|php|aspx?|jsp)$", re.IGNORECASE)
_PATH_SESSION_RE = re.compile(r";jsessionid=[^/;]*", re.IGNORECASE)


def host_key(url: str) -> str:
    """Host with ``www.`` and default ports removed."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return f"{host}:{parsed.port}" if parsed.port and parsed.port not in (80, 443) else host


def dedupe_key(url: str, *, ignore_query: bool = False, similar: bool = False) -> str:
    """One key for every spelling of a page's address.

    @param ignore_query bool - leave the query string out of the key
    @param similar bool - also fold index files, repeated slashes, letter case and session IDs
    """
    parsed = urlparse(url)
    path, params = parsed.path, [] if ignore_query else parse_qsl(parsed.query, keep_blank_values=True)
    if similar:
        path = unquote(f"{path};{parsed.params}" if parsed.params else path)
        path = _INDEX_FILE_RE.sub("/", re.sub(r"/{2,}", "/", _PATH_SESSION_RE.sub("", path))).lower()
        params = [(k, v) for k, v in params if not _SESSION_PARAM_RE.match(k)]
    query = urlencode(sorted((k, v) for k, v in params if not _TRACKING_PARAM_RE.match(k)))
    return f"https://{host_key(url)}{path.rstrip('/') or '/'}" + (f"?{query}" if query else "")
