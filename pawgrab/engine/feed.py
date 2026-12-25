from __future__ import annotations

import asyncio
import html
import re
from xml.etree.ElementTree import ParseError

from lxml import etree

from pawgrab.engine.links import absolute_url
from pawgrab.engine.reader_http import reader_get
from pawgrab.utils.xmlsafe import safe_fromstring

_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"
_RDF_ABOUT = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about"
_CHARSET = re.compile(r"charset\s*=\s*[\"']?([\w.:-]+)", re.I)
_XML_ENCODING = re.compile(rb"^\s*<\?xml[^>]*?encoding\s*=\s*[\"']([\w.:-]+)", re.I)
_LOOSE_AMPERSAND = re.compile(r"<!\[CDATA\[.*?\]\]>|&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-f]+);)(?:[a-z][a-z0-9]*;)?", re.I | re.S)


def _decode(content: bytes, content_type: str) -> str:
    """Decode a feed by its byte-order mark, HTTP charset or XML declaration, in that order."""
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return content.decode("utf-16", "replace")
    declared = _CHARSET.search(content_type)
    in_xml = _XML_ENCODING.match(content.removeprefix(b"\xef\xbb\xbf"))
    charset = declared[1] if declared else in_xml[1].decode() if in_xml else "utf-8"
    try:
        return content.decode(charset, "replace")
    except LookupError:
        return content.decode("utf-8", "replace")


def _parse_xml(text: str):
    """Parse a feed, retrying leniently on undefined entities and bare ``&``."""
    text = text.lstrip("\ufeff \t\r\n")
    try:
        return safe_fromstring(text)
    except ParseError as exc:
        text = _LOOSE_AMPERSAND.sub(lambda m: m[0] if m[0].startswith("<") else html.escape(html.unescape(m[0])), text)
        body = re.sub(r"^<\?xml[^>]*\?>", "", text)
        parser = etree.XMLParser(recover=True, resolve_entities="internal", no_network=True)
        root = etree.fromstring(body.encode("utf-8", "replace"), parser) if body.strip() else None
        if root is None:
            raise ValueError(f"feed is not valid XML: {exc}") from exc
        return root


def _raw(node) -> str | None:
    """An element's stripped text exactly as the XML gives it."""
    return "".join(node.itertext()).strip() or None if node is not None else None


def _text(node) -> str | None:
    """An element's unescaped, stripped text, or None when empty or absent."""
    return html.unescape(_raw(node) or "").strip() or None


def _body(node) -> str | None:
    """Like _text, but text that contains markup is not unescaped."""
    text = _raw(node)
    return text if text and "<" in text else _text(node)


def _atom_link(entry) -> str | None:
    """The entry's rel=alternate link, else its first."""
    links = entry.findall(f"{_ATOM_NS}link")
    for link in links:
        if link.get("rel") in (None, "alternate") and link.get("href"):
            return link.get("href")
    return links[0].get("href") if links and links[0].get("href") else None


def _parse_atom(root, limit: int) -> dict:
    items = []
    for entry in root.findall(f"{_ATOM_NS}entry")[:limit]:
        author = entry.find(f"{_ATOM_NS}author/{_ATOM_NS}name")
        items.append(
            {
                "title": _text(entry.find(f"{_ATOM_NS}title")),
                "link": _atom_link(entry),
                "published": _text(entry.find(f"{_ATOM_NS}published")) or _text(entry.find(f"{_ATOM_NS}updated")),
                "summary": _body(entry.find(f"{_ATOM_NS}summary")) or _body(entry.find(f"{_ATOM_NS}content")),
                "id": _raw(entry.find(f"{_ATOM_NS}id")),
                "author": _text(author),
            }
        )
    return {
        "type": "atom",
        "title": _text(root.find(f"{_ATOM_NS}title")),
        "link": _atom_link(root),
        "description": _text(root.find(f"{_ATOM_NS}subtitle")),
        "items": items,
    }


def _parse_rss(root, limit: int) -> dict:
    """Read RSS 0.9x, 2.0 or 1.0 (RDF) into feed metadata and up to *limit* items."""
    channel = root.find("{*}channel")
    if channel is None:
        raise ValueError("RSS feed has no <channel>")
    ns = channel.tag.removesuffix("channel")
    items = []
    for item in (channel.findall(f"{ns}item") or root.findall(f"{ns}item"))[:limit]:
        guid = item.find(f"{ns}guid")
        permalink = _raw(guid) if guid is not None and guid.get("isPermaLink") != "false" else None
        items.append(
            {
                "title": _text(item.find(f"{ns}title")),
                "link": _raw(item.find(f"{ns}link")) or (permalink if permalink and permalink.startswith("http") else None),
                "published": _text(item.find(f"{ns}pubDate")) or _text(item.find(f"{_DC}date")),
                "summary": _body(item.find(f"{ns}description")) or _body(item.find(_CONTENT)),
                "id": _raw(guid) or item.get(_RDF_ABOUT),
                "author": _text(item.find(f"{ns}author")) or _text(item.find(f"{_DC}creator")),
            }
        )
    return {
        "type": "rss",
        "title": _text(channel.find(f"{ns}title")),
        "link": _raw(channel.find(f"{ns}link")),
        "description": _text(channel.find(f"{ns}description")),
        "items": items,
    }


async def fetch_feed(url: str, *, limit: int = 50) -> dict:
    """Fetch an RSS or Atom feed as metadata plus items. Raises ``ValueError`` when it is not a feed."""
    resp = await reader_get(url)
    if resp.status_code != 200:
        raise ValueError(f"feed returned HTTP {resp.status_code}")
    return await asyncio.to_thread(_read_feed, resp.content, resp.headers.get("content-type") or "", str(resp.url), limit)


def _read_feed(content: bytes, content_type: str, url: str, limit: int) -> dict:
    root = _parse_xml(_decode(content, content_type))
    tag = root.tag.split("}")[-1].lower()
    if tag == "feed":
        feed = _parse_atom(root, limit)
    elif tag in ("rss", "rdf"):
        feed = _parse_rss(root, limit)
    else:
        raise ValueError(f"not an RSS or Atom feed (root <{tag}>)")
    for node in (feed, *feed["items"]):
        if node["link"]:
            node["link"] = absolute_url(node["link"], url)
    feed["count"] = len(feed["items"])
    return feed
