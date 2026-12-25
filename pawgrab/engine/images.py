from __future__ import annotations

import re
import struct
from collections import Counter
from dataclasses import dataclass
from threading import Lock
from xml.etree import ElementTree

import fitz

from pawgrab.engine.assets import decode_data_url
from pawgrab.engine.css import StyleSheets
from pawgrab.engine.image_size import jpeg_size, webp_size
from pawgrab.utils.color import RGBA, contrast, luminance
from pawgrab.utils.xmlsafe import safe_fromstring

_MAX_SIDE = 4096
_SAMPLE_SIDE = 96
_MAX_SVG_NODES = 2_000
_MAX_DRAWN_NUMBERS = 10_000
_MAX_DRAWN_COPIES = 20_000
_MAX_DRAWN_IMAGES = 4
_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
_ELEMENTS = {
    name.lower(): name
    for name in (
        "svg g defs symbol use path rect circle ellipse line polyline polygon text tspan title desc linearGradient radialGradient stop clipPath mask pattern image"
    ).split()
}
_ATTRIBUTES = {
    name.lower(): name
    for name in (
        "id class viewBox preserveAspectRatio width height x y x1 y1 x2 y2 cx cy r rx ry fx fy d points dx dy transform "
        "gradientUnits gradientTransform spreadMethod clipPathUnits maskUnits maskContentUnits patternUnits patternContentUnits patternTransform "
        "offset fill fill-opacity fill-rule stroke stroke-width stroke-opacity stroke-linecap stroke-linejoin stroke-miterlimit stroke-dasharray stroke-dashoffset "
        "opacity color stop-color stop-opacity clip-path clip-rule mask display visibility "
        "font-family font-size font-weight font-style text-anchor dominant-baseline letter-spacing"
    ).split()
}
_PRESENTATION = frozenset(name for name in _ATTRIBUTES if name in ("fill", "stroke", "opacity", "color", "mask", "display") or "-" in name)
_LOCAL_URL = re.compile(r"url\(\s*[\"']?#[\w:.-]+[\"']?\s*\)")
_UNSAFE_VALUE = re.compile(r"url\s*\(|javascript:|expression\s*\(|@import|\\|<|&#", re.I)
_DOCTYPE = re.compile(r"<!DOCTYPE[^\[>]*>", re.I)
_render_lock = Lock()
ElementTree.register_namespace("", _SVG_NS)


class UnsafeImageError(ValueError):
    pass


@dataclass(slots=True)
class Image:
    data: bytes
    mime: str
    width: int | None = None
    height: int | None = None

    @property
    def format(self) -> str:
        return {"image/svg+xml": "svg", "image/x-icon": "ico"}.get(self.mime, self.mime.partition("/")[2])


def _name(tag) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _is_safe(value: str) -> bool:
    return not _UNSAFE_VALUE.search(_LOCAL_URL.sub("", value))


def _sheet_styles(root) -> dict[str, dict[str, str]]:
    """Presentation properties set by the simple class, id and tag rules of an SVG's own ``<style>``."""
    sheets = StyleSheets()
    for el in root.iter():
        if _name(el.tag) == "style" and el.text and len(el.text) < 200_000:
            sheets.add(el.text)
    return {
        rule.selector: {k: v for k, (v, _) in rule.declarations.items() if k in _PRESENTATION}
        for rules in sheets.rules.values()
        for rule in rules
        if re.fullmatch(r"[.#]?[\w-]+", rule.selector)
    }


def _styled(el, rules: dict[str, dict[str, str]]) -> dict[str, str]:
    keys = (_name(el.tag), *(f".{c}" for c in (el.get("class") or "").split()), f"#{el.get('id')}")
    style: dict[str, str] = {}
    for key in keys:
        style.update(rules.get(key, {}))
    for part in (el.get("style") or "").split(";"):
        name, _, value = part.partition(":")
        if name.strip().lower() in _PRESENTATION:
            style[name.strip().lower()] = value.replace("!important", "").strip()
    return style


def _clean(el, rules: dict[str, dict[str, str]], nested: frozenset[str], depth: int = 0) -> ElementTree.Element | None:
    """Copy of an SVG element holding only drawing elements and attributes that cannot load or run anything."""
    tag = "g" if _name(el.tag) == "a" else _ELEMENTS.get(_name(el.tag))
    if tag is None or depth > 100:
        return None
    clean = ElementTree.Element(f"{{{_SVG_NS}}}{tag}")
    for raw, value in {**el.attrib, **_styled(el, rules)}.items():
        name = _ATTRIBUTES.get(_name(raw)) if isinstance(raw, str) else None
        if name and _is_safe(str(value)):
            clean.set(name, str(value))
    if tag in ("use", "image", "linearGradient", "radialGradient", "pattern"):
        href = (el.get("href") or el.get(_XLINK_HREF) or el.get("xlink:href") or "").strip()
        if tag == "image":
            if not href.startswith("data:image/"):
                return None
            try:
                inner = sniff(decode_data_url(href, 1_000_000))
                if inner is None or max(inner.width or 1, inner.height or 1) > _MAX_SIDE:
                    return None
            except ValueError:
                return None
        elif href and (not re.fullmatch(r"#[\w:.-]+", href) or (tag == "use" and href[1:] in nested)):
            return None
        if href:
            clean.set("href", href)
    if tag in ("text", "tspan", "title", "desc"):
        clean.text = el.text
    for child in el:
        kept = _clean(child, rules, nested, depth + 1)
        if kept is not None:
            clean.append(kept)
            if tag in ("text", "tspan"):
                kept.tail = child.tail
    return clean


def sanitize_svg(source) -> bytes:
    """Rebuild an SVG from an allowlist, so scripts, handlers, links and outside references cannot survive.
    @param source bytes | element - a file, or an inline ``<svg>`` already parsed
    """
    if isinstance(source, bytes):
        text = source.decode("utf-16" if source[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", "replace")
        text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
        text = (_DOCTYPE.sub("", text[:4096], count=1) + text[4096:]).strip()
        try:
            source = safe_fromstring(text)
        except Exception as exc:
            raise UnsafeImageError(f"SVG refused: {type(exc).__name__}") from exc
    if _name(source.tag) != "svg":
        raise UnsafeImageError("not an SVG")
    if sum(1 for _ in source.iter()) > _MAX_SVG_NODES:
        raise UnsafeImageError("SVG has too many elements")
    nested = frozenset(el.get("id") for el in source.iter() if el.get("id") and any(_name(child.tag) == "use" for child in el.iter()))
    clean = _clean(source, _sheet_styles(source), nested)
    return ElementTree.tostring(clean, encoding="utf-8")


def _svg_size(data: bytes) -> tuple[int | None, int | None]:
    root = safe_fromstring(data.decode())
    sides = [re.fullmatch(r"\s*(\d+(?:\.\d+)?)(?:px)?\s*", root.get(name) or "") for name in ("width", "height")]
    if all(sides):
        return round(float(sides[0][1])), round(float(sides[1][1]))
    box = re.findall(r"-?\d+(?:\.\d+)?", root.get("viewBox") or "")
    return (round(float(box[2])), round(float(box[3]))) if len(box) == 4 else (None, None)


def _ico_entries(data: bytes) -> list[tuple[int, int, bytes]]:
    """Width, height and bytes of each picture in an icon file, largest first."""
    entries = []
    for i in range(min(struct.unpack("<H", data[4:6])[0], 64)):
        width, height, _, _, _, _, size, offset = struct.unpack("<BBBBHHII", data[6 + 16 * i : 22 + 16 * i])
        entries.append((width or 256, height or 256, data[offset : offset + size]))
    return sorted(entries, key=lambda e: e[0], reverse=True)


def sniff(data: bytes) -> Image | None:
    """Identify an image by its bytes alone; None for anything that is not a known raster format."""
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return Image(data, "image/png", *struct.unpack(">II", data[16:24]))
        if data.startswith(b"\xff\xd8\xff"):
            return Image(data, "image/jpeg", *(jpeg_size(data) or (None, None)))
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return Image(data, "image/gif", *struct.unpack("<HH", data[6:10]))
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return Image(data, "image/webp", *(webp_size(data) or (None, None)))
        if data[:4] == b"\x00\x00\x01\x00" and (entries := _ico_entries(data)):
            return Image(data, "image/x-icon", *entries[0][:2])
        if data[4:8] == b"ftyp" and b"avif" in data[8:32]:
            at = data.find(b"ispe", 0, 4096)
            return Image(data, "image/avif", *(struct.unpack(">II", data[at + 8 : at + 16]) if at > 0 else (None, None)))
    except struct.error:
        return None
    return None


def load_image(data: bytes) -> Image:
    """Identify an image and make it safe to serve: raster files pass unchanged, SVG is rebuilt.
    @raise UnsafeImageError - for anything else
    """
    if image := sniff(data):
        return image
    if b"<svg" not in data[:20_000].replace(b"\0", b"").lower():
        raise UnsafeImageError("not a supported image")
    clean = sanitize_svg(data)
    return Image(clean, "image/svg+xml", *_svg_size(clean))


def _is_light(svg: bytes) -> bool:
    """Whether an SVG is quick to draw; the renderer cannot be interrupted and holds up the whole process."""
    shapes = re.sub(rb'"data:[^"]*"', b'""', svg)
    copies, images = shapes.count(b"<use"), shapes.count(b"<image")
    return copies * shapes.count(b"<") <= _MAX_DRAWN_COPIES and copies * images + images <= _MAX_DRAWN_IMAGES and len(re.findall(rb"\d*\.?\d+", shapes)) <= _MAX_DRAWN_NUMBERS


def _drawable(image: Image) -> tuple[bytes, str] | None:
    """Bytes our renderer can read, or None for formats it cannot."""
    if max(image.width or 1, image.height or 1) > _MAX_SIDE:
        return None
    if image.mime == "image/svg+xml":
        return (image.data, "svg") if _is_light(image.data) else None
    if not image.width or not image.height:
        return None
    if image.mime == "image/x-icon":
        inner = next((sniff(body) for _, _, body in _ico_entries(image.data) if body.startswith(b"\x89PNG")), None)
        return _drawable(inner) if inner else None
    if image.mime in ("image/webp", "image/avif"):
        return None
    return image.data, image.format


def read_pixels(image: Image) -> tuple[list[tuple[RGBA, float]], str | None]:
    """The main colors of an image with their share, and the backgrounds it can be read on.
    @return tuple - colors, then "light", "dark" or "any"; empty and None when the format cannot be decoded
    """
    source = _drawable(image)
    if source is None:
        return [], None
    data, kind = source
    try:
        with _render_lock, fitz.open(stream=data, filetype=kind) as document:
            page = document[0]
            scale = _SAMPLE_SIDE / max(page.rect.width, page.rect.height, 1)
            pixels = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=True)
    except Exception:
        return [], None
    if pixels.n != 4:
        return [], None
    counts: Counter[tuple[int, int, int]] = Counter()
    samples = pixels.samples
    for i in range(0, len(samples), 4):
        alpha = samples[i + 3]
        if alpha > 200:
            counts[tuple(min(255, round(c * 255 / alpha)) for c in samples[i : i + 3])] += 1
    visible = sum(counts.values())
    if not visible:
        return [], None
    grouped: dict[tuple[int, ...], Counter] = {}
    for rgb, count in counts.items():
        grouped.setdefault(tuple(c // 32 for c in rgb), Counter())[rgb] += count
    main = sorted(((group.most_common(1)[0][0], sum(group.values()) / visible) for group in grouped.values()), key=lambda c: -c[1])
    colors = [((*rgb, 1.0), round(share, 3)) for rgb, share in main[:6] if share >= 0.04]
    if visible > 0.97 * pixels.width * pixels.height:
        return colors, "any"
    on_white = sum(n for rgb, n in counts.items() if contrast(luminance((*rgb, 1.0)), 1.0) >= 1.6) / visible
    on_black = sum(n for rgb, n in counts.items() if contrast(luminance((*rgb, 1.0)), 0.0) >= 1.6) / visible
    if on_white >= 0.5 and on_black >= 0.5:
        return colors, "any"
    return colors, "light" if on_white >= on_black else "dark"
