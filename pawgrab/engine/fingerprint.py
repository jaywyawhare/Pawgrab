from __future__ import annotations

import random
from dataclasses import dataclass

from pawgrab.config import settings

_PLATFORMS = ("macos", "windows")


_APPLE_GPU_PROFILES = (
    ("Apple M1", 8, 30),
    ("Apple M1 Pro", 10, 15),
    ("Apple M1 Max", 10, 5),
    ("Apple M2", 8, 20),
    ("Apple M2 Pro", 12, 8),
    ("Apple M2 Max", 12, 3),
    ("Apple M3", 8, 10),
    ("Apple M3 Pro", 12, 5),
    ("Intel(R) Iris(TM) Plus Graphics 640", 4, 2),
    ("Intel(R) Iris(TM) Plus Graphics", 4, 2),
)
_WINDOWS_GPU_PROFILES = (
    ("NVIDIA GeForce RTX 4060", 16, 18),
    ("NVIDIA GeForce RTX 4070", 16, 10),
    ("NVIDIA GeForce RTX 3060", 12, 14),
    ("NVIDIA GeForce RTX 2060", 12, 8),
    ("NVIDIA GeForce GTX 1660 SUPER", 12, 6),
    ("AMD Radeon RX 7600", 16, 5),
    ("Intel(R) UHD Graphics 770", 8, 12),
    ("Intel(R) Iris(R) Xe Graphics", 8, 10),
    ("NVIDIA GeForce RTX 3050", 8, 6),
)
_VIEWPORTS = (
    {"width": 1920, "height": 1080},
    {"width": 1440, "height": 900},
    {"width": 1536, "height": 864},
    {"width": 1366, "height": 768},
    {"width": 2560, "height": 1440},
)
_WIN_VIEWPORTS = (
    {"width": 1920, "height": 1080},
    {"width": 1536, "height": 864},
    {"width": 1366, "height": 768},
    {"width": 2560, "height": 1440},
    {"width": 1600, "height": 900},
)


_TZ_LOCALE = (
    ("America/New_York", "en-US", "en-US,en;q=0.9"),
    ("America/Chicago", "en-US", "en-US,en;q=0.9"),
    ("America/Denver", "en-US", "en-US,en;q=0.9"),
    ("America/Los_Angeles", "en-US", "en-US,en;q=0.9"),
    ("Europe/London", "en-GB", "en-GB,en;q=0.9"),
    ("Europe/Berlin", "en-GB", "en-GB,en;q=0.9,de;q=0.7"),
    ("Europe/Paris", "en-GB", "en-GB,en;q=0.9,fr;q=0.7"),
)


SAFARI_VERSIONS = ("17.5", "17.6", "18.0", "18.3", "18.4")
SAFARI_UA_TEMPLATE = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/{version} Safari/605.1.15"
_CHROME_VERSIONS = ("136.0.0.0", "131.0.0.0")
_CHROME_UA_TEMPLATE = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version} Safari/537.36"
_SEED_MIN = 10_000
_SEED_MAX = 99_999


@dataclass(frozen=True, slots=True)
class FingerprintProfile:
    seed: int
    user_agent: str
    platform: str
    vendor: str
    webgl_vendor: str
    webgl_renderer: str
    hardware_concurrency: int
    device_memory: int
    viewport: dict
    timezone: str
    locale: str
    accept_language: str
    max_touch_points: int


def _seed_from(value) -> int:
    """A seed as an int; 0 means none was given."""
    if isinstance(value, int) and value:
        return value
    if isinstance(value, str) and value:
        return abs(hash(value)) % (_SEED_MAX - _SEED_MIN) + _SEED_MIN
    return 0


def _resolve_platform(platform: str | None) -> str:
    if platform in _PLATFORMS:
        return platform
    return settings.fingerprint_platform if settings.fingerprint_platform in _PLATFORMS else "macos"


def build_profile(seed=None, platform: str | None = None) -> FingerprintProfile:
    """Build a coherent browser identity.
    @param seed int | str - a non-zero seed always gives the same profile; random when empty
    @param platform str - macos (Safari) or windows (Chrome); from the settings when omitted
    """
    resolved = _seed_from(seed) or random.randint(_SEED_MIN, _SEED_MAX)
    rng = random.Random(resolved)
    windows = _resolve_platform(platform) == "windows"
    renderers, concurrencies, weights = zip(*(_WINDOWS_GPU_PROFILES if windows else _APPLE_GPU_PROFILES), strict=True)
    renderer = rng.choices(renderers, weights=weights, k=1)[0]
    if windows:
        device_memory = rng.choice((8, 16) if "RTX" in renderer or "Radeon" in renderer else (8, 16, 32))
        viewport = rng.choice(_WIN_VIEWPORTS)
        user_agent = _CHROME_UA_TEMPLATE.format(version=rng.choice(_CHROME_VERSIONS))
        platform_str, vendor, webgl_vendor = "Win32", "Google Inc.", "Google Inc. (NVIDIA)"
    else:
        if "Pro" in renderer or "Max" in renderer:
            device_memory = rng.choice((16, 32))
        elif "Intel" in renderer:
            device_memory = rng.choice((4, 8))
        else:
            device_memory = 8
        viewport = rng.choice(_VIEWPORTS)
        user_agent = SAFARI_UA_TEMPLATE.format(version=rng.choice(SAFARI_VERSIONS))
        platform_str, vendor, webgl_vendor = "MacIntel", "Apple Computer, Inc.", "Apple Inc."
    timezone, locale, accept_language = rng.choice(_TZ_LOCALE)
    return FingerprintProfile(
        seed=resolved,
        user_agent=user_agent,
        platform=platform_str,
        vendor=vendor,
        webgl_vendor=webgl_vendor,
        webgl_renderer=renderer,
        hardware_concurrency=concurrencies[renderers.index(renderer)],
        device_memory=device_memory,
        viewport=dict(viewport),
        timezone=timezone,
        locale=locale,
        accept_language=accept_language,
        max_touch_points=0,
    )
