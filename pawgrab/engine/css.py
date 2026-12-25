from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

import soupsieve
from bs4 import Tag

from pawgrab.utils.color import find_color, parse_color

MAX_RULES = 40_000
_VIEWPORT_PX = 1280.0
_MAX_VALUE = 2_000
_MAX_FACE_VALUE = 100_000
_MAX_MATCHES = 200_000
_UNLAYERED = 1_000_000

_TOKEN = re.compile(r"""\\.|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|url\(\s*[^"'()\s]+\s*\)|[{};]""", re.I)
_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^"')\s]+))\s*\)(?:\s*format\(\s*["']?([\w-]+)["']?)?""", re.I)
_IMPORT = re.compile(r"""@import\s+(?:url\(\s*)?["']?([^"')\s;]+)["']?\s*\)?\s*(.*)""", re.I | re.S)
_STATEFUL = re.compile(r"::|:(?:hover|focus|active|visited|disabled|checked|target|invalid|valid|before|after|link|placeholder|autofill|open|host|-)", re.I)
_CONDITION = re.compile(r"\(\s*(min|max)-(?:device-)?width\s*:\s*([^)]+)\)")
_RANGE = re.compile(r"\(\s*width\s*(<=|>=|<|>)\s*([^)]+)\)")
_NEVER = re.compile(r"\bprint\b|\bnot\b|scheme\s*:\s*dark|forced-colors|prefers-contrast\s*:\s*(?:more|less)|prefers-reduced|hover\s*:\s*none|portrait|pointer\s*:\s*coarse")
_LENGTH = re.compile(r"^(-?(?:\d+\.?\d*|\.\d+))(px|rem|em|pt|%)?$")
_VAR = re.compile(r"var\(\s*(--[\w-]+)\s*(?:,((?:[^()]|\((?:[^()]|\([^()]*\))*\))*))?\)")
_WEIGHTS = {"normal": "400", "bold": "700"}
_KEYWORDS = frozenset({"", "inherit", "initial", "unset", "revert", "revert-layer"})
_BORDER_STYLES = frozenset({"none", "solid", "dashed", "dotted", "double", "groove", "ridge", "inset", "outset", "hidden"})
_SIDES = ("top", "right", "bottom", "left")
_INHERITED = frozenset({"color", "font-family", "font-size", "font-weight", "line-height", "letter-spacing", "text-transform"})


@dataclass(slots=True)
class Rule:
    selector: str
    declarations: dict[str, tuple[str, bool]]
    layer: int
    order: int
    specificity: tuple[int, int, int]


@dataclass(slots=True)
class Face:
    family: str
    sources: list[tuple[str, str | None]]
    weight: str | None
    style: str | None
    unicode_range: str | None


@dataclass(slots=True)
class _Block:
    kind: str
    prelude: str = ""
    declarations: dict[str, tuple[str, bool]] = field(default_factory=dict)
    layer: str = ""


def px(value: str, em: float = 16.0, rem: float = 16.0) -> float | None:
    """A plain CSS length in pixels, or None for keywords and expressions."""
    match = _LENGTH.match(value.strip().lower())
    if not match or (not match[2] and float(match[1])):
        return None
    return float(match[1]) * {"rem": rem, "em": em, "pt": 4 / 3, "%": em / 100}.get(match[2] or "px", 1.0)


def media_applies(query: str) -> bool:
    """Whether a media query holds on a light desktop screen."""
    for part in query.lower().split(","):
        if _NEVER.search(part):
            continue
        bounds = [(">=" if kind == "min" else "<=", px(size)) for kind, size in _CONDITION.findall(part)]
        bounds += [(op, px(size)) for op, size in _RANGE.findall(part)]
        if all(size is None or (_VIEWPORT_PX >= size if op[0] == ">" else _VIEWPORT_PX <= size) for op, size in bounds):
            return True
    return False


def _join(base_url: str, url: str) -> str:
    """Absolute form of an address in a stylesheet, or "" when it cannot be parsed."""
    try:
        return urljoin(base_url, url) if url else ""
    except ValueError:
        return ""


def _without_comments(text: str) -> str:
    kept, start = [], 0
    while (opened := text.find("/*", start)) >= 0:
        kept.append(text[start:opened])
        closed = text.find("*/", opened + 2)
        if closed < 0:
            return " ".join(kept)
        start = closed + 2
    return " ".join((*kept, text[start:]))


def _split_important(value: str) -> tuple[str, bool]:
    value = value.strip()
    before, mark, after = value.rpartition("!")
    return (before.strip(), True) if mark and after.strip().lower() == "important" else (value, False)


def split_commas(text: str) -> list[str]:
    """Split on commas that are outside brackets."""
    parts, depth, start = [], 0, 0
    for i, char in enumerate(text):
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        elif char == "," and depth <= 0:
            parts.append(text[start:i])
            start = i + 1
    return [p.strip() for p in (*parts, text[start:]) if p.strip()]


def _specificity(selector: str) -> tuple[int, int, int]:
    plain = re.sub(r":where\([^)]*\)", "", re.sub(r"\\.", "x", selector))
    ids = plain.count("#")
    classes = len(re.findall(r"\.[\w-]|\[|(?<!:):(?!:|not|is)[a-z]", plain))
    return ids, classes, len(re.findall(r"(?:^|[\s>+~(])[a-z][\w-]*", plain))


def _last_compound(selector: str) -> str:
    plain = re.sub(r"\([^()]*\)|\[[^\]]*\]", "", re.sub(r"\([^()]*\)", "", selector))
    return re.split(r"(?<!\\)[\s>+~]+", plain.strip())[-1]


def _index_key(selector: str) -> str:
    """The id, class or tag an element must have for a selector to match it."""
    last = _last_compound(selector)
    for mark in "#.":
        if match := re.search(rf"(?<!\\)\{mark}((?:\\.|[\w-])+)", last):
            return mark + re.sub(r"\\(.)", r"\1", match[1])
    tag = re.match(r"[a-zA-Z][\w-]*", last)
    return tag[0].lower() if tag else "*"


class StyleSheets:
    def __init__(self) -> None:
        self.rules: dict[str, list[Rule]] = {}
        self.faces: list[Face] = []
        self._layers: dict[str, int] = {}
        self._count = 0
        self._matches_left = _MAX_MATCHES
        self._matchers: dict[str, object | None] = {}
        self._computed: dict[int, tuple[Tag, dict[str, str]]] = {}

    def add(self, text: str, base_url: str = "") -> list[str]:
        """Read one stylesheet.
        @return list[str] - absolute URLs it imports
        """
        text = _without_comments(text)
        imports: list[str] = []
        stack: list[_Block] = []
        start = 0
        for token in _TOKEN.finditer(text):
            mark = token[0]
            if mark not in "{};":
                continue
            chunk = text[start : token.start()].strip()
            start = token.end()
            if mark == "{":
                stack.append(self._open(chunk, stack))
                continue
            self._statement(chunk, stack, imports, base_url)
            if mark == "}" and stack:
                self._close(stack.pop(), base_url)
        while stack:
            self._close(stack.pop(), base_url)
        return imports

    def _open(self, prelude: str, stack: list[_Block]) -> _Block:
        parent = stack[-1] if stack else _Block("group")
        lower = prelude.lower()
        if parent.kind == "skip" or parent.kind == "style":
            nested = parent.kind == "style" and lower.startswith("@media") and "hover" not in lower and media_applies(lower[6:])
            return _Block("style", declarations=parent.declarations, layer=parent.layer) if nested else _Block("skip")
        if not lower.startswith("@"):
            return _Block("style", prelude, layer=parent.layer)
        if lower.startswith("@font-face"):
            return _Block("face")
        if lower.startswith("@layer"):
            name = ".".join(filter(None, (parent.layer, prelude[6:].strip() or f"anonymous-{len(self._layers)}")))
            self._layers.setdefault(name, len(self._layers))
            return _Block("group", layer=name)
        applies = lower.startswith("@supports") or (lower.startswith("@media") and media_applies(lower[6:]))
        return _Block("group" if applies else "skip", layer=parent.layer)

    def _statement(self, chunk: str, stack: list[_Block], imports: list[str], base_url: str) -> None:
        if not chunk:
            return
        block = stack[-1] if stack else None
        if block is None or block.kind == "group":
            if chunk.lower().startswith("@layer"):
                for name in chunk[6:].split(","):
                    self._layers.setdefault(".".join(filter(None, (block.layer if block else "", name.strip()))), len(self._layers))
            elif match := _IMPORT.match(chunk):
                url = _join(base_url, match[1])
                if url and media_applies(re.sub(r"(?:layer|supports)(?:\([^)]*\))?", "", match[2])):
                    imports.append(url)
            return
        name, colon, value = chunk.partition(":")
        if not colon or block.kind == "skip" or len(value) > (_MAX_FACE_VALUE if block.kind == "face" else _MAX_VALUE):
            return
        name = name.strip()
        value, important = _split_important(value)
        name = name if name.startswith("--") else name.lower()
        if important or not block.declarations.get(name, ("", False))[1]:
            block.declarations.pop(name, None)
            block.declarations[name] = (value, important)

    def _close(self, block: _Block, base_url: str) -> None:
        if block.kind == "face":
            self._add_face(block.declarations, base_url)
        if block.kind != "style" or not block.prelude or not block.declarations:
            return
        layer = self._layers.get(block.layer, _UNLAYERED)
        for selector in split_commas(block.prelude):
            if self._count >= MAX_RULES:
                return
            if len(selector) > 500 or ":has(" in selector or _STATEFUL.search(re.sub(r"\\.", "", selector)):
                continue
            self._count += 1
            self.rules.setdefault(_index_key(selector), []).append(Rule(selector, block.declarations, layer, self._count, _specificity(selector)))

    def _add_face(self, declarations: dict[str, tuple[str, bool]], base_url: str) -> None:
        def read(name: str) -> str | None:
            return declarations.get(name, (None, False))[0]

        sources = []
        for double, single, bare, kind in _URL.findall(read("src") or ""):
            written = double or single or bare
            url = _join(base_url, written) if not written.startswith("data:") else ""
            if url:
                sources.append((url, kind or None))
        family = (read("font-family") or "").strip(" \"'")
        if family and len(self.faces) < 1_000:
            self.faces.append(Face(family, sources, read("font-weight"), read("font-style"), read("unicode-range")))

    def _matches(self, rule: Rule, el: Tag) -> bool:
        self._matches_left -= 1
        if self._matches_left < 0:
            return False
        if rule.selector not in self._matchers:
            try:
                self._matchers[rule.selector] = soupsieve.compile(rule.selector)
            except Exception:
                self._matchers[rule.selector] = None
        matcher = self._matchers[rule.selector]
        return matcher is not None and matcher.match(el)

    def _cascade(self, el: Tag) -> dict[str, str]:
        """Winning declarations of an element, weakest first."""
        keys = {"*", el.name.lower(), *(f".{c}" for c in el.get_attribute_list("class") if c), f"#{el.get('id')}"}
        matched = [rule for key in keys for rule in self.rules.get(key, ()) if self._matches(rule, el)]
        matched.sort(key=lambda r: (r.layer, r.specificity, r.order))
        ordered = [(name, value, important) for rule in matched for name, (value, important) in rule.declarations.items()]
        for part in str(el.get("style") or "")[:10_000].split(";"):
            name, colon, value = part.partition(":")
            if colon and len(value) <= _MAX_VALUE:
                ordered.append((name.strip() if name.strip().startswith("--") else name.strip().lower(), *_split_important(value)))
        ordered.sort(key=lambda d: d[2])
        winners: dict[str, str] = {}
        for name, value, _ in ordered:
            winners.pop(name, None)
            winners[name] = value
        return winners

    def computed(self, el: Tag) -> dict[str, str]:
        """Styles the sheets give an element, inheritance and variables included; what no rule sets is absent."""
        if id(el) in self._computed:
            return self._computed[id(el)][1]
        lineage = [el, *(p for p in el.parents if isinstance(p, Tag) and p.name != "[document]")]
        style: dict[str, str] = {}
        for node in reversed(lineage):
            if id(node) not in self._computed:
                self._computed[id(node)] = (node, self._resolve(self._cascade(node), style))
            style = self._computed[id(node)][1]
        return style

    def _resolve(self, cascade: dict[str, str], parent: dict[str, str]) -> dict[str, str]:
        style = {k: v for k, v in parent.items() if k in _INHERITED or k.startswith("--")}
        style.update({k: v for k, v in cascade.items() if k.startswith("--") and len(v) <= _MAX_VALUE})
        rem = px(style.get("--pawgrab-rem", "16px")) or 16.0
        em = px(parent.get("font-size", "16px")) or 16.0
        own: dict[str, str] = {}
        for name, value in cascade.items():
            if name.startswith("--"):
                continue
            value = substitute(value, style)
            if value is not None and value.lower() not in _KEYWORDS:
                own.update(_expand(name, value))
        if size := own.get("font-size"):
            pixels = px(size, em, rem)
            own["font-size"] = f"{pixels:g}px" if pixels is not None else size
            em = pixels or em
        for name, value in own.items():
            own[name] = _to_pixels(name, value, em, rem)
        style.update(own)
        if not parent:
            style["--pawgrab-rem"] = f"{em:g}px"
        return style


def _to_pixels(name: str, value: str, em: float, rem: float) -> str:
    if name == "line-height":
        size = float(value) * em if re.fullmatch(r"\d*\.?\d+", value) else px(value, em, rem)
        return value if size is None else f"{round(size, 2):g}px"
    if name == "font-weight":
        return _WEIGHTS.get(value.lower(), value)
    if name.startswith("padding-") or name in ("letter-spacing", "border-width", "border-radius"):
        lengths = [px(token, em, rem) if "%" not in token else None for token in value.split()]
        return " ".join(f"{round(size, 3):g}px" for size in lengths) if lengths and None not in lengths else value
    return value


def substitute(value: str, variables: dict[str, str]) -> str | None:
    """Replace ``var()`` references, or None when one has no value."""
    for _ in range(12):
        match = _VAR.search(value)
        if match is None:
            return None if "var(" in value else value
        found = variables.get(match[1], match[2])
        if found is None or len(value) + len(found) > _MAX_VALUE:
            return None
        value = value[: match.start()] + found.strip() + value[match.end() :]
    return None


def _expand(name: str, value: str) -> dict[str, str]:
    """Longhands of the shorthand properties a style guide needs."""
    if name == "background":
        return {"background-color": find_color(value) or "transparent", **({"background-image": value} if "gradient(" in value else {})}
    if name in ("padding", "padding-inline", "padding-block"):
        parts = value.split() if "(" not in value else [value]
        if not 1 <= len(parts) <= 4:
            return {}
        if name == "padding":
            top, right, bottom, left = (parts[i] if len(parts) > i else parts[1] if i == 3 and len(parts) > 1 else parts[0] for i in range(4))
            return dict(zip((f"padding-{side}" for side in _SIDES), (top, right, bottom, left), strict=True))
        sides = ("left", "right") if name.endswith("inline") else ("top", "bottom")
        return {f"padding-{sides[0]}": parts[0], f"padding-{sides[1]}": parts[-1]}
    if name in ("padding-inline-start", "padding-inline-end"):
        return {"padding-left" if name.endswith("start") else "padding-right": value}
    if name == "border":
        tokens = re.sub(r"\([^)]*\)", "", value).split()
        style = next((t for t in tokens if t.lower() in _BORDER_STYLES), "none")
        width = next((t for t in tokens if px(t) is not None), "0" if style == "none" else "3px")
        color = find_color(value)
        return {"border-style": style, "border-width": width, **({"border-color": color} if color else {})}
    if name == "font":
        match = re.match(r"(.*?)((?:\d|\.\d)[\d.]*(?:px|rem|em|%|pt))\s*(?:/\s*([\w.%]+))?\s+(.+)$", value)
        if not match:
            return {}
        weight = re.search(r"\b(bold|[1-9]00)\b", match[1])
        found = {"font-size": match[2], "font-family": match[4], "font-weight": weight[1] if weight else "400"}
        return {**found, **({"line-height": match[3]} if match[3] else {})}
    if name in ("color", "background-color", "border-color") and not parse_color(value):
        return {}
    return {name: value}
