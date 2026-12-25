from __future__ import annotations

import math
import re

RGBA = tuple[int, int, int, float]

_FUNCTION = re.compile(r"(rgba?|hsla?|oklch|oklab|lch|lab|color)\(([^()]*)\)", re.I)
_NUMBER = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?(%|deg|turn|rad)?$", re.I)
_NAMED = {
    "black": "000000", "white": "ffffff", "red": "ff0000", "green": "008000", "blue": "0000ff", "yellow": "ffff00", "orange": "ffa500",
    "purple": "800080", "gray": "808080", "grey": "808080", "silver": "c0c0c0", "navy": "000080", "teal": "008080", "maroon": "800000",
    "lime": "00ff00", "aqua": "00ffff", "cyan": "00ffff", "fuchsia": "ff00ff", "magenta": "ff00ff", "olive": "808000", "gold": "ffd700",
    "pink": "ffc0cb", "crimson": "dc143c", "tomato": "ff6347", "coral": "ff7f50", "indigo": "4b0082", "whitesmoke": "f5f5f5",
    "lightgray": "d3d3d3", "lightgrey": "d3d3d3", "darkgray": "a9a9a9", "darkgrey": "a9a9a9", "dimgray": "696969", "dimgrey": "696969",
}  # fmt: skip


def _number(token: str, whole: float) -> float:
    """A CSS number, with percentages taken of *whole* and angles in degrees."""
    if token == "none":
        return 0.0
    match = _NUMBER.match(token)
    if not match:
        raise ValueError(token)
    unit = (match[1] or "").lower()
    value = float(token[: len(token) - len(unit)])
    if unit == "%":
        return value / 100 * whole
    return value * {"turn": 360, "rad": 180 / math.pi}.get(unit, 1)


def _encode(linear: float) -> int:
    linear = min(max(linear, 0.0), 1.0)
    return round(255 * (12.92 * linear if linear <= 0.0031308 else 1.055 * linear ** (1 / 2.4) - 0.055))


def _decode(channel: float) -> float:
    c = channel / 255
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _from_oklab(lightness: float, a: float, b: float) -> tuple[int, int, int]:
    long = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
    medium = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
    short = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (
        _encode(4.0767416621 * long - 3.3077115913 * medium + 0.2309699292 * short),
        _encode(-1.2684380046 * long + 2.6097574011 * medium - 0.3413193965 * short),
        _encode(-0.0041960863 * long - 0.7034186147 * medium + 1.7076147010 * short),
    )


def _from_lab(lightness: float, a: float, b: float) -> tuple[int, int, int]:
    """CIE Lab at D50, as CSS defines it, to sRGB."""
    fy = (lightness + 16) / 116
    fx, fz = fy + a / 500, fy - b / 200
    x, y, z = (white * (f**3 if f**3 > 0.008856 else (116 * f - 16) / 903.3) for white, f in ((0.96422, fx), (1.0, fy), (0.82521, fz)))
    return (
        _encode(3.1341359 * x - 1.6173863 * y - 0.4906619 * z),
        _encode(-0.9787955 * x + 1.9162544 * y + 0.0334427 * z),
        _encode(0.0719554 * x - 0.2289768 * y + 1.4053860 * z),
    )


def _from_hsl(hue: float, saturation: float, lightness: float) -> tuple[int, int, int]:
    def channel(n: int) -> int:
        k = (n + hue / 30) % 12
        return round(255 * (lightness - saturation * min(lightness, 1 - lightness) * max(-1, min(k - 3, 9 - k, 1))))

    return channel(0), channel(8), channel(4)


def _polar(chroma: float, hue: float) -> tuple[float, float]:
    return chroma * math.cos(math.radians(hue)), chroma * math.sin(math.radians(hue))


def _from_function(name: str, body: str) -> RGBA:
    main, _, slash = body.partition("/")
    tokens = main.replace(",", " ").split()
    if name == "color":
        if tokens.pop(0).lower() != "srgb" or len(tokens) < 3:
            raise ValueError("unsupported color space")
        return *(min(max(round(_number(t, 1) * 255), 0), 255) for t in tokens[:3]), _number(slash.strip() or "1", 1)
    alpha = slash.strip() or (tokens[3] if len(tokens) > 3 else "1")
    first, second, third = tokens[:3]
    if name.startswith("rgb"):
        rgb = tuple(min(max(round(_number(t, 255)), 0), 255) for t in (first, second, third))
    elif name.startswith("hsl"):
        rgb = _from_hsl(_number(first, 360) % 360, min(max(_number(second.rstrip("%"), 1) / 100, 0), 1), min(max(_number(third.rstrip("%"), 1) / 100, 0), 1))
    elif name == "oklab":
        rgb = _from_oklab(_number(first, 1), _number(second, 0.4), _number(third, 0.4))
    elif name == "oklch":
        rgb = _from_oklab(_number(first, 1), *_polar(_number(second, 0.4), _number(third, 360)))
    elif name == "lab":
        rgb = _from_lab(_number(first, 100), _number(second, 125), _number(third, 125))
    else:
        rgb = _from_lab(_number(first, 100), *_polar(_number(second, 150), _number(third, 360)))
    return *rgb, min(max(_number(alpha, 1), 0.0), 1.0)


def parse_color(value: str | None) -> RGBA | None:
    """A CSS color as red, green, blue and alpha, or None when it is not a plain color."""
    text = (value or "").strip().lower()
    if text == "transparent":
        return 0, 0, 0, 0.0
    text = f"#{_NAMED[text]}" if text in _NAMED else text
    if re.fullmatch(r"#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})", text):
        digits = text[1:] if len(text) > 5 else "".join(c * 2 for c in text[1:])
        r, g, b, a = (int(digits[i : i + 2] or "ff", 16) for i in range(0, 8, 2))
        return r, g, b, round(a / 255, 3)
    match = _FUNCTION.fullmatch(text)
    if not match:
        return None
    try:
        return _from_function(match[1], match[2])
    except (ValueError, IndexError, OverflowError):
        return None


def find_color(value: str) -> str | None:
    """The first color inside a shorthand value such as ``1px solid #ccc``."""
    without_images = re.sub(r"(?:url|gradient)\((?:[^()]|\([^()]*\))*\)", " ", value, flags=re.I)
    for token in _FUNCTION.findall(without_images):
        candidate = f"{token[0]}({token[1]})"
        if parse_color(candidate):
            return candidate
    return next((t for t in re.split(r"[\s,]+", without_images) if parse_color(t)), None)


def to_hex(color: RGBA) -> str:
    """``#rrggbb``, or ``#rrggbbaa`` when the color is see-through."""
    r, g, b, a = color
    return f"#{r:02x}{g:02x}{b:02x}" + ("" if a >= 0.995 else f"{round(a * 255):02x}")


def luminance(color: RGBA) -> float:
    """Relative luminance as defined for contrast ratios, from 0 to 1."""
    r, g, b = (_decode(c) for c in color[:3])
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: float, b: float) -> float:
    """Contrast ratio between two luminances."""
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


def oklab(color: RGBA) -> tuple[float, float, float]:
    r, g, b = (_decode(c) for c in color[:3])
    long = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    medium = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    short = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (
        0.2104542553 * long + 0.7936177850 * medium - 0.0040720468 * short,
        1.9779984951 * long - 2.4285922050 * medium + 0.4505937099 * short,
        0.0259040371 * long + 0.7827717662 * medium - 0.8086757660 * short,
    )


def is_chromatic(color: RGBA) -> bool:
    """Whether a color has a clear hue rather than being a grey."""
    lightness, a, b = oklab(color)
    return math.hypot(a, b) > 0.04 and 0.15 < lightness < 0.98


def distance(a: RGBA, b: RGBA) -> float:
    """Perceived difference between two colors; under 0.03 is hard to see."""
    return math.dist(oklab(a), oklab(b))
