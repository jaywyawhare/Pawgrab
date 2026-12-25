from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from itertools import islice
from typing import Any

from bs4 import NavigableString

from pawgrab.engine.css import StyleSheets, px, substitute
from pawgrab.engine.measure import BOX_PROPS, TEXT_PROPS
from pawgrab.models.brand import BrandColor, BrandFont, Components, ComponentStyle, FontFace, ScaleStep, TextStyle
from pawgrab.utils.color import RGBA, contrast, distance, find_color, is_chromatic, luminance, oklab, parse_color, to_hex
from pawgrab.utils.text import make_soup
from pawgrab.utils.url_safety import host_matches

_MAX_HTML = 3_000_000
_SAME_COLOR = 0.03
_MAX_COLORS = 12
_MAX_FACES = 24
_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_BRAND_VARIABLE = re.compile(r"(?:^|-)(?:brand|primary|accent)(?:-|$)", re.I)
_BUTTON_CLASS = re.compile(r"(?:^|[\s_-])(?:btn|button|cta)(?:[\s_-]|$)", re.I)
_CARD_CLASS = re.compile(r"(?:^|[\s_-])(?:card|tile|panel)(?:[\s_-]|$)", re.I)
_TEXT_INPUTS = frozenset({"text", "email", "search", "tel", "url", "password", "number", ""})


@dataclass(slots=True)
class Facts:
    method: str
    background: RGBA | None = None
    background_stated: bool = True
    text: RGBA | None = None
    roles: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    tallies: dict[str, list[tuple[str, float]]] = field(default_factory=dict)
    logos: list[dict[str, Any]] = field(default_factory=list)
    variables: dict[str, RGBA] = field(default_factory=dict)

    @property
    def trust(self) -> float:
        return 0.95 if self.method == "computed" else 0.65


def read_measured(raw: Any) -> Facts | None:
    """Facts from the browser's measurements, keeping only values of the expected type and size."""
    if not isinstance(raw, dict) or not isinstance(raw.get("roles"), dict) or not isinstance(raw.get("tallies"), dict):
        return None
    roles: dict[str, list[dict[str, Any]]] = {}
    for role, entries in raw["roles"].items():
        kept = [e for e in entries[:20] if isinstance(e, dict) and isinstance(e.get("style"), dict)] if isinstance(entries, list) else []
        roles[str(role)] = [
            {
                "style": {str(k): v[:600] for k, v in e["style"].items() if isinstance(v, str)},
                "count": int(e.get("count") or 1),
                "weight": float(e.get("weight") or 1),
            }
            for e in kept
        ]
    tallies = {
        str(name): [(str(p[0])[:600], float(p[1])) for p in pairs[:40] if isinstance(p, list) and len(p) == 2 and isinstance(p[1], int | float)]
        for name, pairs in raw["tallies"].items()
        if isinstance(pairs, list)
    }
    logos = [logo for logo in raw.get("logos") or [] if isinstance(logo, dict) and isinstance(logo.get("value"), str)][:6]
    return Facts("computed", parse_color(raw.get("background")), not raw.get("background_unset"), parse_color(raw.get("text")), roles, tallies, logos)


def _add(roles: dict, role: str, style: dict[str, str], weight: float) -> None:
    if not style:
        return
    entries = roles.setdefault(role, [])
    match = next((e for e in entries if e["style"] == style), None)
    if match is None:
        entries.append({"style": style, "count": 1, "weight": weight})
    else:
        match["count"] += 1
        match["weight"] += weight


def _pick(style: dict[str, str], names: tuple[str, ...]) -> dict[str, str]:
    return {name: style[name] for name in names if name in style}


def read_stylesheets(html: str, sheets: StyleSheets) -> Facts:
    """Facts worked out from the page's CSS rules, for when no browser can measure them."""
    soup = make_soup(html[:_MAX_HTML])
    body = soup.body or soup
    root_style = sheets.computed(soup.html) if soup.html else {}
    page_style = sheets.computed(body) if body is not soup else {}
    background = next((c for c in (parse_color(s.get("background-color")) for s in (page_style, root_style)) if c and c[3]), None)
    roles: dict[str, list[dict[str, Any]]] = {}
    elements = {
        **{h: soup.find_all(h, limit=10) for h in _HEADINGS},
        "body": [el for el in soup.find_all(["p", "li", "dd", "blockquote"], limit=300) if len(_excerpt(el)) >= 20][:40],
        "link": [el for el in soup.find_all("a", href=True, limit=200) if not _BUTTON_CLASS.search(_class_of(el)) and _excerpt(el)][:40],
    }
    for role, found in elements.items():
        for el in found:
            _add(roles, role, _pick(sheets.computed(el), TEXT_PROPS), min(len(_excerpt(el)), 80))
    for el in soup.find_all(["button", "a", "input", "textarea", "select"], limit=600):
        style = sheets.computed(el)
        kind = str(el.get("type") or "").lower()
        if el.name in ("textarea", "select") or (el.name == "input" and kind in _TEXT_INPUTS):
            if any(name in style for name in BOX_PROPS):
                _add(roles, "input", _pick(style, TEXT_PROPS + BOX_PROPS), 1)
            continue
        label = str(el.get("value") or "") if el.name == "input" else _excerpt(el)
        if (el.name != "a" and kind in ("submit", "button", "")) or _BUTTON_CLASS.search(_class_of(el)):
            if 0 < len(label) <= 40 and _is_boxed(style):
                _add(roles, "button", _pick(style, TEXT_PROPS + BOX_PROPS), 1)
    for el in soup.find_all(["div", "article", "li", "section", "a"], class_=_CARD_CLASS, limit=60):
        style = sheets.computed(el)
        if _is_boxed(style) and len(_excerpt(el)) >= 20:
            _add(roles, "card", _pick(style, ("color", *BOX_PROPS)), 1)
    counts = {name: Counter() for name in ("background", "text", "border", "spacing", "radius", "shadow")}
    for el in soup.find_all(True, limit=600):
        if el.find_parent("head") is not None or el.name in ("script", "style", "head"):
            continue
        _tally(sheets.computed(el), counts)
    for role in roles.values():
        role.sort(key=lambda e: -e["weight"])
    tallies = {name: [(value, float(n)) for value, n in counter.most_common(40)] for name, counter in counts.items()}
    return Facts("css", background, background is not None, parse_color(page_style.get("color")), roles, tallies)


def _excerpt(el) -> str:
    """The start of an element's text; enough to tell a label from a paragraph."""
    strings = (str(node) for node in islice(el.descendants, 400) if type(node) is NavigableString)
    return " ".join(" ".join(strings).split())[:200]


def _class_of(el) -> str:
    return f"{' '.join(el.get_attribute_list('class'))} {el.get('id') or ''}" if el.get("class") or el.get("id") else ""


def _is_boxed(style: dict[str, str]) -> bool:
    """Whether a style paints a box: a fill, a visible border or a shadow."""
    fill = parse_color(style.get("background-color"))
    bordered = style.get("border-style", "none") != "none" and (px(style.get("border-width", "0").split()[0] or "0") or 0) > 0
    return bool(fill and fill[3]) or bordered or "gradient(" in style.get("background-image", "") or style.get("box-shadow", "none") != "none"


def _tally(style: dict[str, str], counts: dict[str, Counter]) -> None:
    for name, prop in (("background", "background-color"), ("text", "color")):
        color = parse_color(style.get(prop))
        if color and color[3]:
            counts[name][style[prop]] += 1
    if style.get("border-style", "none") != "none" and parse_color(style.get("border-color")):
        counts["border"][style["border-color"]] += 1
    for side in ("top", "right", "bottom", "left"):
        value = style.get(f"padding-{side}", "")
        if 0 < (px(value) or 0) <= 200:
            counts["spacing"][value] += 1
    if (radius := style.get("border-radius")) and any(px(part) for part in radius.split()):
        counts["radius"][radius] += 1
    if (shadow := style.get("box-shadow")) and shadow != "none":
        counts["shadow"][shadow] += 1


def root_variables(html_tag: Any, sheets: StyleSheets) -> dict[str, RGBA]:
    """Color variables of the page root whose names mark them as brand colors."""
    style = sheets.computed(html_tag) if html_tag is not None else {}
    found: dict[str, RGBA] = {}
    for name, value in style.items():
        if name.startswith("--") and _BRAND_VARIABLE.search(name[2:]) and len(found) < 60:
            color = parse_color(substitute(value, style))
            if color and color[3] >= 0.99:
                found[name] = color
    return found


def _families(stack: str) -> list[str]:
    return [name for part in stack.split(",") if (name := part.strip(" \"'"))][:12]


def _color(value: str | None) -> str | None:
    color = parse_color(value)
    return to_hex(color) if color and color[3] else None


def _dominant(entries: list[dict[str, Any]]) -> tuple[dict[str, str], int, float]:
    """The most used style of a role, how many elements have it, and its share."""
    top = max(entries, key=lambda e: e["weight"])
    return top["style"], top["count"], top["weight"] / (sum(e["weight"] for e in entries) or 1)


def _text_fields(style: dict[str, str]) -> dict[str, Any]:
    stack = _families(style.get("font-family", ""))
    return {
        "font_family": stack[0] if stack else None,
        "font_stack": stack,
        **{prop.replace("-", "_"): style[prop] for prop in ("font-size", "font-weight", "line-height", "letter-spacing") if style.get(prop)},
        "text_transform": style.get("text-transform") if style.get("text-transform") not in (None, "none") else None,
        "color": _color(style.get("color")),
    }


def _typography(facts: Facts) -> dict[str, TextStyle]:
    found: dict[str, TextStyle] = {}
    for role in (*_HEADINGS, "body", "link"):
        entries = facts.roles.get(role) or (facts.roles.get("text") if role == "body" else None)
        if entries:
            style, count, share = _dominant(entries)
            found[role] = TextStyle(**_text_fields(style), samples=count, confidence=round(facts.trust * (0.6 + 0.4 * share), 2))
    return found


def _component(entry: dict[str, Any], facts: Facts, share: float) -> ComponentStyle:
    style = entry["style"]
    text = _text_fields(style)
    sides = [style.get(f"padding-{side}") for side in ("top", "right", "bottom", "left")]
    if None in sides:
        padding = None
    elif len(set(sides)) == 1:
        padding = sides[0]
    else:
        padding = f"{sides[0]} {sides[1]}" if sides[0] == sides[2] and sides[1] == sides[3] else " ".join(sides)
    border = None
    width = style.get("border-width", "0px")
    if style.get("border-style", "none") != "none" and any(px(part) for part in width.split()):
        border = " ".join(filter(None, (width, style["border-style"], _color(find_color(style.get("border-color", ""))))))
    image = style.get("background-image", "")
    fields = {
        "background_color": _color(style.get("background-color")),
        "background_image": image if "gradient(" in image else None,
        "border": border,
        "border_radius": style.get("border-radius") if style.get("border-radius") not in (None, "0px", "0") else None,
        "padding": padding,
        "box_shadow": style.get("box-shadow") if style.get("box-shadow") not in (None, "none") else None,
    }
    declared = {**fields, "color": text["color"], "font_family": style.get("font-family"), **{k: text.get(k) for k in ("font_size", "font_weight", "line_height")}}
    css = " ".join(f"{name.replace('_', '-')}: {value};" for name, value in declared.items() if value)
    return ComponentStyle(**text, **fields, samples=entry["count"], confidence=round(facts.trust * (0.6 + 0.4 * share), 2), css=css)


def _fill(entry: dict[str, Any]) -> RGBA | None:
    color = parse_color(entry["style"].get("background-color"))
    return color if color and color[3] >= 0.5 else None


def _button_score(entry: dict[str, Any], page: RGBA | None) -> float:
    """How much a button stands out: a filled, colorful, repeated one is the main action."""
    fill = _fill(entry)
    if fill is None:
        return (2.0 if "gradient(" in entry["style"].get("background-image", "") else 0.0) + min(entry["count"], 5) * 0.01
    apart = contrast(luminance(fill), luminance(page)) if page else 3.0
    _, a, b = oklab(fill)
    return (3.0 if is_chromatic(fill) else 1.0) * min(apart, 4.5) / 4.5 + (a * a + b * b) ** 0.5 + min(entry["count"], 5) * 0.15


def _look(entry: dict[str, Any]) -> tuple:
    style = entry["style"]
    return tuple(_color(style.get(p)) for p in ("background-color", "color")) + (style.get("background-image", "none"), _color(style.get("border-color")))


def _components(facts: Facts) -> Components:
    buttons = sorted(facts.roles.get("button") or [], key=lambda e: _button_score(e, facts.background), reverse=True)
    total = sum(e["count"] for e in buttons) or 1
    found: dict[str, ComponentStyle] = {}
    if buttons:
        found["button_primary"] = _component(buttons[0], facts, buttons[0]["count"] / total)
        others = [e for e in buttons[1:] if _look(e) != _look(buttons[0])]
        if others:
            second = max(others, key=lambda e: e["count"])
            found["button_secondary"] = _component(second, facts, second["count"] / total)
    for role in ("input", "card"):
        if entries := facts.roles.get(role):
            top = max(entries, key=lambda e: e["count"])
            found[role] = _component(top, facts, top["count"] / sum(e["count"] for e in entries))
    return Components(**found)


def _scale(pairs: list[tuple[str, float]], limit: int) -> list[ScaleStep]:
    return [ScaleStep(value=value, count=round(count)) for value, count in pairs[:limit]]


def _fonts(facts: Facts, typography: dict[str, TextStyle], components: Components, sheets: StyleSheets) -> list[BrandFont]:
    used: dict[str, list[str]] = {}
    named = [*typography.items(), ("button", components.button_primary), ("input", components.input)]
    for role, style in named:
        if style and style.font_family and role not in used.setdefault(style.font_family, []):
            used[style.font_family].append(role)
    fonts = []
    for family, roles in used.items():
        faces, hosts = [], []
        for face in sheets.faces:
            if face.family.lower() != family.lower() or not face.sources or len(faces) >= _MAX_FACES:
                continue
            url, kind = min(face.sources, key=_font_age)
            if any(f.url == url and f.weight == face.weight and f.style == face.style for f in faces):
                continue
            faces.append(FontFace(url=url, format=kind or _font_format(url), weight=face.weight, style=face.style, unicode_range=face.unicode_range))
            hosts.append(url)
        source = None
        if hosts:
            source = "google" if host_matches(hosts[0], "gstatic.com", "googleapis.com") else "adobe" if host_matches(hosts[0], "typekit.net") else "hosted"
        fonts.append(BrandFont(family=family, source=source, used_for=roles, faces=faces))
    return fonts


def _font_age(source: tuple[str, str | None]) -> int:
    """Rank of a font file, modern formats first."""
    url, kind = source
    kind = (kind or _font_format(url) or "").lower()
    order = ("woff2", "woff", "truetype", "ttf", "opentype", "otf")
    return order.index(kind) if kind in order else len(order)


def _font_format(url: str) -> str | None:
    match = re.search(r"\.(woff2?|ttf|otf|eot)(?:[?#]|$)", url, re.I)
    return match[1].lower() if match else None


class _Palette:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def find(self, color: RGBA) -> dict[str, Any] | None:
        near = [(distance(e["color"], color), e) for e in self.entries]
        gap, entry = min(near, key=lambda n: n[0], default=(1.0, None))
        return entry if gap < _SAME_COLOR else None

    def vote(self, color: RGBA | None, source: str, score: float) -> None:
        """Count one use of a color, joining shades too close to tell apart."""
        if color is None or color[3] < 0.5:
            return
        entry = self.find(color)
        if entry is None:
            entry = {"color": color, "votes": {}, "role": None}
            self.entries.append(entry)
        entry["votes"][source] = max(entry["votes"].get(source, 0), score)


def rank_colors(facts: Facts, components: Components, *, logo_colors: list[tuple[RGBA, float]] = (), theme_color: RGBA | None = None) -> list[BrandColor]:
    """Colors of a page with their roles, most characteristic first; primary is what the main button, logo, links and named variables agree on best."""
    palette = _Palette()

    def weigh(color: RGBA | None, colorful: float, grey: float) -> float:
        return 0.0 if color is None else colorful if is_chromatic(color) else grey

    button = parse_color(components.button_primary.background_color) if components.button_primary else None
    palette.vote(button, "button", weigh(button, 3.0, 1.2))
    link = _role_color(facts, "link")
    palette.vote(link, "link", weigh(link, 1.2, 0.1))
    for color, share in logo_colors:
        palette.vote(color, "logo", weigh(color, 1.0 + 1.8 * share, 0.8 * share))
    palette.vote(theme_color, "theme-color", weigh(theme_color, 1.5, 0.1))
    for name, source in (("background", "page"), ("text", "text"), ("border", "border")):
        pairs = facts.tallies.get(name) or []
        total = sum(n for _, n in pairs) or 1
        for value, count in pairs:
            color = parse_color(value)
            if count / total >= (0.005 if color and is_chromatic(color) else 0.02):
                palette.vote(color, source, weigh(color, {"page": 1.0, "text": 0.5, "border": 0.3}[source] * (0.4 + 0.6 * count / total), 0.05))
    for name, color in facts.variables.items():
        if entry := palette.find(color):
            entry["votes"].setdefault(name, 1.0 if is_chromatic(color) else 0.2)
    if facts.background_stated or facts.method == "computed":
        palette.vote(facts.background, "page", 0.05)
    text = _role_color(facts, "body") or facts.text
    palette.vote(text, "text", 0.05)
    border = next((c for c in (parse_color(v) for v, _ in facts.tallies.get("border") or []) if c), None)
    surface = parse_color(components.card.background_color) if components.card else None
    palette.vote(surface, "card", 0.05)

    def score(entry: dict[str, Any]) -> float:
        return sum(entry["votes"].values())

    def claim(color: RGBA | None, role: str) -> None:
        entry = palette.find(color) if color and color[3] >= 0.5 else None
        if entry and entry["role"] is None:
            entry["role"] = role

    claim(facts.background, "background")
    ranked = sorted((e for e in palette.entries if e["role"] is None), key=score, reverse=True)
    if ranked and score(ranked[0]) >= 0.8:
        ranked[0]["role"] = "primary"
    claim(text, "text")
    claim(parse_color(components.button_secondary.background_color) if components.button_secondary else None, "secondary")
    claim(link, "link")
    claim(surface, "surface")
    claim(border, "border")
    accent = next((e for e in ranked if e["role"] is None and is_chromatic(e["color"]) and score(e) >= 0.6), None)
    if accent:
        accent["role"] = "accent"
    order = {"primary": 0, "secondary": 1, "accent": 2, "background": 3, "text": 4, "link": 5, "surface": 6, "border": 7}
    listed = sorted(palette.entries, key=lambda e: (order.get(e["role"], 8), -score(e)))
    colors = []
    for entry in listed[:_MAX_COLORS]:
        agreeing = sum(1 for vote in entry["votes"].values() if vote >= 0.4)
        sure = {0: 0.5, 1: 0.65, 2: 0.85}.get(agreeing, 1.0) if entry["role"] in ("primary", "accent") else 1.0
        if entry["role"] == "background" and not facts.background_stated:
            entry["votes"] = {"browser default": 0.0, **{k: v for k, v in entry["votes"].items() if k != "page"}}
            sure = 0.6
        sources = sorted(entry["votes"], key=entry["votes"].get, reverse=True)[:6]
        colors.append(BrandColor(hex=to_hex(entry["color"]), role=entry["role"], sources=sources, confidence=round(facts.trust * sure, 2)))
    return colors


def _role_color(facts: Facts, role: str) -> RGBA | None:
    entries = facts.roles.get(role)
    return parse_color(_dominant(entries)[0].get("color")) if entries else None


def build_styleguide(facts: Facts, sheets: StyleSheets, *, logo_colors: list[tuple[RGBA, float]] = (), theme_color: RGBA | None = None) -> dict[str, Any]:
    """Style guide fields shared by the brand and style guide responses."""
    typography = _typography(facts)
    components = _components(facts)
    spacing = _scale(sorted(facts.tallies.get("spacing") or [], key=lambda p: -p[1]), 12)
    return {
        "mode": None if facts.background is None else "dark" if luminance(facts.background) < 0.18 else "light",
        "typography": typography,
        "colors": rank_colors(facts, components, logo_colors=logo_colors, theme_color=theme_color),
        "spacing": sorted(spacing, key=lambda s: px(s.value) or 0),
        "radii": _scale(facts.tallies.get("radius") or [], 6),
        "shadows": _scale(facts.tallies.get("shadow") or [], 6),
        "fonts": _fonts(facts, typography, components, sheets),
        "components": components,
    }
