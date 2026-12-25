from __future__ import annotations

import random
import re
from dataclasses import dataclass, replace

from pawgrab.engine.fingerprint import SAFARI_VERSIONS, FingerprintProfile
from pawgrab.models.render import RenderOptions, Viewport


@dataclass(frozen=True, slots=True)
class _Phone:
    model: str
    screen: tuple[int, int]
    viewport_height: int
    scale: float
    gpu: str
    cores: int


_IPHONES = (
    _Phone("iPhone 14", (390, 844), 664, 3, "Apple GPU", 4),
    _Phone("iPhone 15 Pro", (393, 852), 659, 3, "Apple GPU", 4),
    _Phone("iPhone 15 Pro Max", (430, 932), 739, 3, "Apple GPU", 4),
)
_ANDROIDS = (
    _Phone("Pixel 7", (412, 915), 839, 2.625, "Mali-G710", 8),
    _Phone("Pixel 8", (412, 915), 839, 2.625, "Mali-G715", 9),
    _Phone("SM-S911B", (360, 780), 657, 3, "Adreno (TM) 740", 8),
)
_IPHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS {os} like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/{version} Mobile/15E148 Safari/604.1"
_ANDROID_UA = "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Mobile Safari/537.36"
_PHONE_JS = """
(function() {
    const define = (target, name, get) => {
        try { Object.defineProperty(target, name, {get, configurable: true}); } catch (e) {}
    };
    define(navigator, 'maxTouchPoints', () => 5);
    define(window, 'outerWidth', () => __WIDTH__);
    define(window, 'outerHeight', () => __SCREEN_HEIGHT__);
    define(window, 'screenY', () => 0);
    define(window.screen, 'availHeight', () => __SCREEN_HEIGHT__);
    define(window.screen, 'availTop', () => 0);
    if (!__ANDROID__) {
        define(navigator, 'deviceMemory', () => undefined);
        delete Navigator.prototype.userAgentData;
        return;
    }
    define(navigator, 'plugins', () => []);
    define(navigator, 'mimeTypes', () => []);
    define(navigator, 'pdfViewerEnabled', () => false);
    const old = navigator.userAgentData;
    if (!old) return;
    const brands = old.brands;
    const low = {brands, mobile: true, platform: 'Android'};
    define(navigator, 'userAgentData', () => ({
        ...low,
        toJSON() { return low; },
        getHighEntropyValues(hints) {
            return old.getHighEntropyValues(hints).then(v => ({
                ...v, ...low, architecture: '', bitness: '', model: '__MODEL__', platformVersion: '14.0.0',
            }));
        },
    }));
})();
"""
_WINDOW_JS = """
(function() {
    for (const [name, value] of [['outerWidth', __WIDTH__], ['outerHeight', __HEIGHT__ + 88]]) {
        try { Object.defineProperty(window, name, {get: () => value, configurable: true}); } catch (e) {}
    }
})();
"""


def fill_script(script: str, **values) -> str:
    """A script with its ``__NAME__`` placeholders replaced."""
    for name, value in values.items():
        script = script.replace(f"__{name}__", str(value))
    return script


def chrome_major(user_agent: str) -> str:
    """Major version of the Chrome a user agent claims to be."""
    m = re.search(r"Chrome/(\d+)", user_agent)
    return m.group(1) if m else "136"


def client_hints(user_agent: str, platform: str, *, mobile: bool = False) -> dict[str, str]:
    """Client hint headers that agree with a Chrome user agent."""
    major = chrome_major(user_agent)
    brands = f'"Not A(Brand";v="8", "Chromium";v="{major}", "Google Chrome";v="{major}"'
    return {"sec-ch-ua": brands, "sec-ch-ua-mobile": "?1" if mobile else "?0", "sec-ch-ua-platform": f'"{platform}"'}


@dataclass(frozen=True, slots=True)
class Emulation:
    viewport: Viewport | None = None
    mobile: bool = False
    color_scheme: str | None = None

    @classmethod
    def from_options(cls, options: RenderOptions) -> Emulation | None:
        """The emulation a request asks for, or None when it keeps the default browser."""
        if not (options.viewport or options.mobile or options.color_scheme):
            return None
        return cls(options.viewport, options.mobile, options.color_scheme)

    def identity(self, profile: FingerprintProfile) -> FingerprintProfile:
        """The profile with this emulation applied: a phone of the same vendor, or another window size."""
        if self.viewport:
            return replace(profile, viewport=self.viewport.model_dump())
        if not self.mobile:
            return profile
        phone = _phone_for(profile)
        rng = random.Random(profile.seed)
        shared = {
            "viewport": {"width": phone.screen[0], "height": phone.viewport_height},
            "webgl_renderer": phone.gpu,
            "hardware_concurrency": phone.cores,
            "max_touch_points": 5,
        }
        if profile.platform == "Win32":
            vendor = "ARM" if phone.gpu.startswith("Mali") else "Qualcomm"
            user_agent = _ANDROID_UA.format(major=chrome_major(profile.user_agent))
            return replace(profile, user_agent=user_agent, platform="Linux armv81", webgl_vendor=vendor, device_memory=8, **shared)
        version = rng.choice(SAFARI_VERSIONS)
        return replace(profile, user_agent=_IPHONE_UA.format(os=version.replace(".", "_"), version=version), platform="iPhone", device_memory=4, **shared)

    def context_options(self, original: FingerprintProfile, *, browser_type: str) -> dict:
        """Browser context options that go with the emulated identity.
        @param original FingerprintProfile - the profile before emulation
        """
        options: dict = {}
        if self.color_scheme:
            options["color_scheme"] = self.color_scheme
        if self.viewport:
            options["screen"] = {side: max(self.viewport.model_dump()[side], original.viewport[side]) for side in ("width", "height")}
        if self.mobile:
            phone = _phone_for(original)
            options |= {"screen": dict(zip(("width", "height"), phone.screen, strict=True)), "device_scale_factor": phone.scale, "has_touch": True}
            if browser_type != "firefox":
                options["is_mobile"] = True
        return options

    def client_hints(self, profile: FingerprintProfile) -> dict[str, str]:
        """Client hint headers that replace the desktop ones on an Android identity."""
        if not (self.mobile and profile.vendor.startswith("Google")):
            return {}
        return client_hints(profile.user_agent, "Android", mobile=True)

    def init_script(self, original: FingerprintProfile) -> str | None:
        """Script that makes the page's own view of the device agree with a phone; runs after the evasion script."""
        if not self.mobile:
            return None
        phone = _phone_for(original)
        android = str(original.platform == "Win32").lower()
        return fill_script(_PHONE_JS, WIDTH=phone.screen[0], SCREEN_HEIGHT=phone.screen[1], ANDROID=android, MODEL=phone.model)

    async def apply_to_page(self, page) -> None:
        """Set the window size and color scheme on a page whose context already exists."""
        if self.viewport:
            await page.set_viewport_size(self.viewport.model_dump())
            await page.add_init_script(fill_script(_WINDOW_JS, WIDTH=self.viewport.width, HEIGHT=self.viewport.height))
        if self.color_scheme:
            await page.emulate_media(color_scheme=self.color_scheme)


def _phone_for(profile: FingerprintProfile) -> _Phone:
    return random.Random(profile.seed).choice(_ANDROIDS if profile.platform == "Win32" else _IPHONES)
