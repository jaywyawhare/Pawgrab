from __future__ import annotations

import re
from collections.abc import Iterator
from itertools import islice
from urllib.parse import unquote

from pawgrab.engine.converter import html_to_text
from pawgrab.models.page_outputs import PhoneNumber
from pawgrab.utils.text import inline_text

MAX_CONTACTS = 500
_EMAIL = re.compile(r"(?<![\w.%+'-])[\w%+'-][\w.%+'-]{0,63}@(?:[^\W_](?:[\w-]{0,61}[^\W_])?\.){1,8}[^\W\d_]{2,24}(?![\w@-])")
_FILE_SUFFIXES = frozenset("avif bmp css gif htm html ico jpeg jpg js json mjs mp3 mp4 pdf php png scss svg tif tiff ts vue webm webp woff xml zip".split())

_COUNTRY = re.compile(r"1|7|2[07]|3[0-469]|4[013-9]|5[1-8]|6[0-6]|8[1246]|9[0-58]|2[1-69]\d|35\d|37\d|38\d|42\d|50\d|59\d|6[7-9]\d|8[05789]\d|9[679]\d")
_NATIONAL_LENGTH = {
    "1": (10, 10),
    "7": (10, 10),
    "31": (9, 9),
    "32": (8, 9),
    "33": (9, 9),
    "34": (9, 9),
    "39": (6, 11),
    "41": (9, 9),
    "44": (9, 10),
    "45": (8, 8),
    "46": (7, 9),
    "47": (8, 8),
    "48": (9, 9),
    "61": (9, 9),
    "65": (8, 8),
    "81": (9, 10),
    "86": (10, 11),
    "91": (10, 10),
    "351": (9, 9),
    "353": (7, 9),
}
_GAP = r"(?:[ ().\-\u2010-\u2013]{0,3}|/)"
_EXTENSION = r"(?:[ ,;]{0,2}(?:ext(?:ension|n)?\.?|x) ?(?P<ext>\d{1,6}))?"
_INTERNATIONAL = re.compile(rf"(?<![\w+])\+ ?\(?\d(?:{_GAP}\d){{7,18}}{_EXTENSION}(?!\d)", re.I)
_NORTH_AMERICAN = re.compile(rf"(?<![\w.+/=#-])(?:1[ .-])?(?:\([2-9]\d\d\) ?|[2-9]\d\d[.-])[2-9]\d\d[ .-]\d{{4}}{_EXTENSION}(?![\w-]|\.\d|/\d)", re.I)
_LABELLED = re.compile(
    r"\b(?:(?:tele?(?:phone|fon|fono)?|tél|téléphone|teléfono|phone|fax|whatsapp)(?: (?:no|number))?[.:]?|(?:call(?: us)?|mobile|mob|cell|ph|hotline|helpline)\s*:)"
    rf"\s*(?P<number>\(?\d(?:{_GAP}\d){{6,14}}){_EXTENSION}(?![\w-]|\.\d|/\d)",
    re.I,
)
_DATE = re.compile(r"(?:19|20)\d\d[-/. ]\d\d?[-/. ]\d\d?|\d\d?[-/. ]\d\d?[-/. ](?:19|20)\d\d")


def _decode_cfemail(encoded: str) -> str:
    """Address behind the placeholder that a CDN swaps back in when the page loads."""
    try:
        data = bytes.fromhex(encoded)
    except ValueError:
        return ""
    return bytes(byte ^ data[0] for byte in data[1:]).decode("utf-8", "ignore") if data else ""


def _email_sources(tree, html: str) -> Iterator[str]:
    for el in tree.iter("a", "area"):
        href = (el.get("href") or "").strip()
        if href[:7].lower() == "mailto:":
            yield from unquote(href[7:].split("?")[0]).split(",")
        elif "/cdn-cgi/l/email-protection#" in href:
            yield _decode_cfemail(href.rpartition("#")[2].split("?")[0])
    for el in tree.xpath("//*[@data-cfemail]"):
        yield _decode_cfemail(el.get("data-cfemail"))
    yield html_to_text(html)


def find_emails(tree, html: str) -> list[str]:
    """Email addresses of a page in document order, links first."""
    found: dict[str, str] = {}
    for source in _email_sources(tree, html):
        for match in _EMAIL.finditer(source):
            local, _, domain = match[0].strip("'").rpartition("@")
            local = local.rstrip(".")
            if ".." in local or not local or domain.rpartition(".")[2].lower() in _FILE_SUFFIXES:
                continue
            found.setdefault(f"{local}@{domain}".lower(), f"{local}@{domain.lower()}")
            if len(found) >= MAX_CONTACTS:
                return list(found.values())
    return list(found.values())


def _valid_international(digits: str) -> bool:
    match = _COUNTRY.match(digits)
    if not match or not 8 <= len(digits) <= 15:
        return False
    country, national = match[0], digits[match.end() :]
    low, high = _NATIONAL_LENGTH.get(country, (5, 13))
    if not low <= len(national) <= high or len(set(national)) == 1:
        return False
    if country == "1":
        return national[0] in "23456789" and national[3] in "23456789"
    return country == "39" or national[0] != "0"


def _international(text: str) -> tuple[str, str] | None:
    """Longest run of digit groups that forms an international number, as (E.164, text)."""
    groups = [m for m in re.finditer(r"\d+", text) if text[m.start() - 1 : m.end() + 1] != "(0)" or not m.start()]
    for count in range(len(groups), 0, -1):
        digits = "".join(m[0] for m in groups[:count])
        if _valid_international(digits):
            return f"+{digits}", text[: groups[count - 1].end()]
    return None


def _normalise(text: str) -> str | None:
    """Number of a tel link or of text that is labelled as a phone number."""
    if text.startswith(("+", "00")):
        parsed = _international(text.removeprefix("00") if text.startswith("00") else text)
        return parsed[0] if parsed else None
    digits = re.sub(r"\D", "", text)
    if len(digits) == 11 and digits[0] == "1" and _valid_international(digits):
        return f"+{digits}"
    return digits if 7 <= len(digits) <= 15 and len(set(digits)) > 1 and not _DATE.fullmatch(text) else None


def _phones_in_links(tree) -> Iterator[PhoneNumber]:
    for el in tree.iter("a", "area"):
        href = (el.get("href") or "").strip()
        if href[:4].lower() != "tel:":
            continue
        written, *parameters = re.split(r"[;,?]", unquote(href[4:]).strip().removeprefix("//"))
        written = written.strip()
        if written and not re.search(r"[^\W\d_]", written) and (number := _normalise(written)):
            extension = next((p[4:] for p in parameters if re.fullmatch(r"ext=\d{1,6}", p, re.I)), None)
            label = inline_text(el)
            yield PhoneNumber(number=number, text=label if len(label) <= 40 and sum(map(str.isdigit, label)) >= 7 else written, extension=extension)


def _phones_in_text(text: str) -> Iterator[PhoneNumber]:
    taken: list[PhoneNumber] = []

    def claim(match: re.Match, number: str, written: str) -> str:
        taken.append(PhoneNumber(number=number, text=written.strip(), extension=match["ext"]))
        return "\0" * len(match[0])

    def international(match: re.Match) -> str:
        parsed = _international(match[0][: match.start("ext") - match.start()] if match["ext"] else match[0])
        return claim(match, *parsed) if parsed else "\0" * len(match[0])

    def north_american(match: re.Match) -> str:
        written = match[0][: match.start("ext") - match.start()] if match["ext"] else match[0]
        digits = re.sub(r"\D", "", written)[-10:]
        return claim(match, f"+1{digits}", re.sub(r"[ ,;]*(?:ext\w*\.?|x) ?$", "", written, flags=re.I)) if _valid_international(f"1{digits}") else match[0]

    def labelled(match: re.Match) -> str:
        number = _normalise(match["number"])
        return claim(match, number, match["number"]) if number else match[0]

    for pattern, handler in ((_INTERNATIONAL, international), (_NORTH_AMERICAN, north_american), (_LABELLED, labelled)):
        text = pattern.sub(handler, text)
    yield from taken


def _same_number(a: str, b: str) -> bool:
    """Whether two forms are one number, one of them possibly without its country code."""
    if a == b:
        return True
    international, national = (a, b) if a.startswith("+") else (b, a)
    return international.startswith("+") and not national.startswith("+") and len(national) >= 9 and international.endswith(national.lstrip("0"))


def find_phone_numbers(tree, html: str) -> list[PhoneNumber]:
    """Phone numbers of a page, links first; bare digit runs without a label are ignored."""
    found: list[PhoneNumber] = []
    for source in (_phones_in_links(tree), _phones_in_text(html_to_text(html))):
        for phone in islice(source, MAX_CONTACTS * 4):
            known = next((p for p in found if _same_number(p.number, phone.number) and (not p.extension or not phone.extension or p.extension == phone.extension)), None)
            if known is None:
                found.append(phone)
            else:
                if phone.number.startswith("+"):
                    known.number = phone.number
                known.extension = known.extension or phone.extension
            if len(found) >= MAX_CONTACTS:
                return found
    return found
