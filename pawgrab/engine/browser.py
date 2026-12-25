from __future__ import annotations

import asyncio
import os
import random
import re
import shutil
import tempfile
import time
from urllib.parse import unquote, urlparse

import structlog
from patchright.async_api import Browser, BrowserContext, Page, async_playwright

from pawgrab.config import settings
from pawgrab.engine import access
from pawgrab.engine.antibot import ACCEPT_HTML
from pawgrab.engine.egress import EgressFilter
from pawgrab.engine.emulation import chrome_major, client_hints, fill_script
from pawgrab.engine.fingerprint import build_profile
from pawgrab.engine.geoip import resolve_proxy_geo
from pawgrab.utils.url_safety import SSRFError, assert_allowed_target, assert_public_peer, assert_public_url, guards_private_addresses, site_of

logger = structlog.get_logger()


def _redact_endpoint(url: str) -> str:
    """The scheme://host:port of a CDP endpoint, so its auth token is never logged."""
    try:
        p = urlparse(url)
        return f"{p.scheme}://{p.hostname}:{p.port}" if p.hostname else "<endpoint>"
    except Exception:
        return "<endpoint>"


def _proxy_settings(proxy_url: str) -> dict[str, str]:
    """Playwright's proxy option, with the credentials it ignores inside a URL split out."""
    parsed = urlparse(proxy_url)
    if not parsed.username:
        return {"server": proxy_url}
    host = parsed.netloc.rpartition("@")[2]
    return {"server": f"{parsed.scheme}://{host}", "username": unquote(parsed.username), "password": unquote(parsed.password or "")}


def _assert_allowed_chain(response) -> None:
    """Check every redirect hop of a navigation against the domain limits of the caller's key."""
    key = access.current()
    request = response.request if response is not None and key is not None and key.limits_domains else None
    while request is not None:
        assert_allowed_target(request.url)
        request = request.redirected_from


async def goto_public(page, url: str, **kwargs):
    """``page.goto`` that reports a redirect refused by the egress filter as SSRFError."""
    hops = [url]

    def _on_request(req):
        if req.is_navigation_request():
            hops.append(req.url)

    page.on("request", _on_request)
    try:
        response = await page.goto(url, **kwargs)
    except Exception as exc:
        if "ERR_SOCKS" in str(exc):
            await assert_public_url(hops[-1])
        raise
    finally:
        page.remove_listener("request", _on_request)
    _assert_allowed_chain(response)
    return response


async def assert_public_server(response, url: str) -> None:
    """Raise SSRFError when a browser response came from a private address."""
    try:
        addr = await response.server_addr()
    except Exception:
        return
    if isinstance(addr, dict):
        assert_public_peer(addr.get("ipAddress"), url)


async def reached_state(page, state: str, timeout: int) -> bool:
    """Wait for a load state; False when the page did not reach it in time."""
    try:
        await page.wait_for_load_state(state, timeout=timeout)
    except Exception:
        return False
    return True


async def close_quietly(closable) -> None:
    try:
        await closable.close()
    except Exception:
        pass


_HARMFUL_DEFAULT_ARGS = frozenset(
    {
        "--enable-automation",
        "--disable-popup-blocking",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-extensions",
    }
)
_STEALTH_CHROMIUM_ARGS = (
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--no-service-autorun",
    "--no-pings",
    "--test-type",
    "--hide-scrollbars",
    "--mute-audio",
    "--password-store=basic",
    "--use-mock-keychain",
    "--disable-infobars",
    "--disable-breakpad",
    "--disable-component-extensions-with-background-pages",
    "--disable-ipc-flooding-protection",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--homepage=about:blank",
    "--fingerprinting-canvas-image-data-noise",
    "--fingerprinting-canvas-measuretext-noise",
    "--fingerprinting-client-rects-noise",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--force-webrtc-ip-handling-policy",
    "--enforce-webrtc-ip-permission-check",
    "--blink-settings=primaryHoverType=2,availableHoverTypes=2,primaryPointerType=4,availablePointerTypes=4",
    "--disable-gpu-sandbox",
    "--disable-partial-raster",
    "--disable-skia-runtime-opts",
    "--disable-2d-canvas-clip-aa",
    "--disable-lcd-text",
    "--force-color-profile=srgb",
    "--font-render-hinting=none",
    "--disable-font-subpixel-positioning",
    "--disable-domain-reliability",
    "--disable-client-side-phishing-detection",
    "--disable-sync",
    "--disable-translate",
    "--disable-voice-input",
    "--disable-hang-monitor",
    "--disable-prompt-on-repost",
    "--disable-background-networking",
    "--disable-default-apps",
    "--metrics-recording-only",
    "--safebrowsing-disable-auto-update",
    "--no-proxy-server",
    "--disable-cookie-encryption",
    "--disable-crash-reporter",
    "--crash-dumps-dir=/tmp",
    "--enable-features=NetworkService,NetworkServiceInProcess,TrustTokens,TrustTokensAlwaysAllowIssuance",
    "--disable-dev-shm-usage",
    "--disable-session-crashed-bubble",
    "--disable-search-engine-choice-screen",
    "--suppress-message-center-popups",
    "--noerrdialogs",
    "--disable-logging",
    "--log-level=3",
    "--enable-async-dns",
    "--enable-tcp-fast-open",
    "--enable-web-bluetooth",
    "--enable-simple-cache-backend",
    "--enable-surface-synchronization",
    "--aggressive-cache-discard",
    "--ignore-gpu-blocklist",
    "--disable-threaded-animation",
    "--disable-threaded-scrolling",
    "--disable-checker-imaging",
    "--disable-image-animation-resync",
    "--disable-new-content-rendering-timeout",
    "--run-all-compositor-stages-before-draw",
    "--disable-layer-tree-host-memory-pressure",
    "--disable-background-timer-throttling",
    "--prerender-from-omnibox=disabled",
    "--autoplay-policy=user-gesture-required",
    "--disable-offer-upload-credit-cards",
    "--disable-offer-store-unmasked-wallet-cards",
    "--disable-cloud-import",
    "--disable-print-preview",
    "--disable-gesture-typing",
    "--disable-wake-on-wifi",
    "--window-size=1920,1080",
    "--window-position=0,0",
    "--start-maximized",
    "--disable-popup-blocking",
    "--lang=en-US,en",
    "--accept-lang=en-US,en;q=0.9",
    "--disable-features=IsolateOrigins,site-per-process,TranslateUI,AutofillServerCommunication,AudioServiceOutOfProcess,BlinkGenPropertyTrees",
)
_FINGERPRINT_EVASION_JS = """
(function() {
    const UNMASKED_VENDOR_WEBGL = 37445;
    const UNMASKED_RENDERER_WEBGL = 37446;
    const VENDOR = "__WEBGL_VENDOR__";
    const RENDERER = "__RENDERER__";
    function patchGetParameter(proto) {
        const orig = proto.getParameter;
        proto.getParameter = function(param) {
            if (param === UNMASKED_VENDOR_WEBGL) return VENDOR;
            if (param === UNMASKED_RENDERER_WEBGL) return RENDERER;
            return orig.call(this, param);
        };
    }
    patchGetParameter(WebGLRenderingContext.prototype);
    if (typeof WebGL2RenderingContext !== 'undefined') {
        patchGetParameter(WebGL2RenderingContext.prototype);
    }
})();
// __BEGIN_CANVAS_NOISE__
(function() {
    const origGetImageData = CanvasRenderingContext2D.prototype.getImageData;
    const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
    const noiseR = (Math.random() * 3 + 1) | 0;
    const noiseG = (Math.random() * 3 + 1) | 0;
    const noiseB = (Math.random() * 3 + 1) | 0;
    CanvasRenderingContext2D.prototype.getImageData = function() {
        const imageData = origGetImageData.apply(this, arguments);
        if (imageData.data.length < 500000) {
            const d = imageData.data;
            for (let i = 0; i < d.length; i += 4) {
                d[i]     = (d[i]     + noiseR) & 0xFF;
                d[i + 1] = (d[i + 1] - noiseG) & 0xFF;
                d[i + 2] = (d[i + 2] + noiseB) & 0xFF;
            }
        }
        return imageData;
    };
    HTMLCanvasElement.prototype.toDataURL = function() {
        const ctx = this.getContext('2d');
        if (ctx && this.width * this.height < 125000) {
            const x = (Math.random() * this.width) | 0;
            const y = (Math.random() * this.height) | 0;
            const px = ctx.getImageData(x, y, 1, 1);
            px.data[0] = (px.data[0] + noiseR) & 0xFF;
            ctx.putImageData(px, x, y);
        }
        return origToDataURL.apply(this, arguments);
    };
})();
// __END_CANVAS_NOISE__
(function() {
    if (typeof AudioContext === 'undefined' && typeof webkitAudioContext === 'undefined') return;
    const audioNoise = Math.random() * 0.0001;
    const origGetFloat = AnalyserNode.prototype.getFloatFrequencyData;
    AnalyserNode.prototype.getFloatFrequencyData = function(array) {
        origGetFloat.call(this, array);
        for (let i = 0; i < array.length; i++) {
            array[i] += audioNoise * (i % 2 === 0 ? 1 : -1);
        }
    };
})();
Object.defineProperty(navigator, 'vendor', {
    get: () => '__VENDOR__',
    configurable: true,
});
Object.defineProperty(navigator, 'platform', {
    get: () => '__PLATFORM__',
    configurable: true,
});
Object.defineProperty(navigator, 'deviceMemory', {
    get: () => __DEVICE_MEMORY__,
    configurable: true,
});
Object.defineProperty(navigator, 'hardwareConcurrency', {
    get: () => __HARDWARE_CONCURRENCY__,
    configurable: true,
});
Object.defineProperty(navigator, 'maxTouchPoints', {
    get: () => 0,
    configurable: true,
});
(function() {
    const fakePlugins = [
        {name: 'PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format',
         length: 1, item: function(i) { return this[i]; },
         0: {type: 'application/pdf', suffixes: 'pdf', description: 'Portable Document Format'}},
        {name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer', description: '',
         length: 1, item: function(i) { return this[i]; },
         0: {type: 'application/pdf', suffixes: 'pdf', description: ''}},
        {name: 'Chromium PDF Viewer', filename: 'internal-pdf-viewer', description: '',
         length: 1, item: function(i) { return this[i]; },
         0: {type: 'application/pdf', suffixes: 'pdf', description: ''}},
        {name: 'Microsoft Edge PDF Viewer', filename: 'internal-pdf-viewer', description: '',
         length: 1, item: function(i) { return this[i]; },
         0: {type: 'application/pdf', suffixes: 'pdf', description: ''}},
        {name: 'WebKit built-in PDF', filename: 'internal-pdf-viewer', description: '',
         length: 1, item: function(i) { return this[i]; },
         0: {type: 'application/pdf', suffixes: 'pdf', description: ''}},
    ];
    Object.defineProperty(navigator, 'plugins', {
        get: () => {
            const arr = fakePlugins;
            arr.item = function(i) { return this[i]; };
            arr.namedItem = function(name) { return this.find(p => p.name === name); };
            arr.refresh = function() {};
            return arr;
        },
        configurable: true,
    });
    Object.defineProperty(navigator, 'mimeTypes', {
        get: () => {
            const mimes = [{type: 'application/pdf', suffixes: 'pdf', description: 'Portable Document Format'}];
            mimes.item = function(i) { return this[i]; };
            mimes.namedItem = function(name) { return this.find(m => m.type === name); };
            return mimes;
        },
        configurable: true,
    });
})();
// __BEGIN_WEBRTC_BLOCK__
(function() {
    if (typeof RTCPeerConnection !== 'undefined') {
        const origRTC = RTCPeerConnection;
        window.RTCPeerConnection = function(config) {
            if (config && config.iceServers) {
                config.iceServers = [];
            }
            return new origRTC(config);
        };
        window.RTCPeerConnection.prototype = origRTC.prototype;
    }
    if (typeof webkitRTCPeerConnection !== 'undefined') {
        window.webkitRTCPeerConnection = window.RTCPeerConnection;
    }
})();
// __END_WEBRTC_BLOCK__
if (navigator.permissions) {
    const origQuery = navigator.permissions.query;
    navigator.permissions.query = function(desc) {
        if (desc.name === 'notifications') {
            return Promise.resolve({state: 'prompt', onchange: null});
        }
        return origQuery.call(this, desc);
    };
}
try {
    if (typeof Notification !== 'undefined') {
        Object.defineProperty(Notification, 'permission', {
            get: () => 'prompt',
            configurable: true,
        });
    }
} catch (e) {}
(function() {
    try {
        const W = __VIEWPORT_W__, H = __VIEWPORT_H__;
        Object.defineProperty(window, 'outerWidth', {get: () => W + __OUTER_DX__, configurable: true});
        Object.defineProperty(window, 'outerHeight', {get: () => H + __OUTER_DY__, configurable: true});
        Object.defineProperty(window, 'screenX', {get: () => 0, configurable: true});
        Object.defineProperty(window, 'screenY', {get: () => __SCREEN_Y__, configurable: true});
        const scr = window.screen;
        Object.defineProperty(scr, 'availWidth', {get: () => scr.width, configurable: true});
        Object.defineProperty(scr, 'availHeight', {get: () => scr.height - __AVAIL_DY__, configurable: true});
        Object.defineProperty(scr, 'availTop', {get: () => __AVAIL_TOP__, configurable: true});
        Object.defineProperty(scr, 'availLeft', {get: () => 0, configurable: true});
    } catch (e) {}
})();
(function() {
    if (!('gpu' in navigator) || !navigator.gpu) return;
    const fakeInfo = {
        vendor: '__GPU_VENDOR_LC__',
        architecture: '__GPU_ARCH__',
        device: '',
        description: '',
    };
    const origRequestAdapter = navigator.gpu.requestAdapter.bind(navigator.gpu);
    navigator.gpu.requestAdapter = function(...args) {
        return origRequestAdapter(...args).then(function(adapter) {
            if (!adapter) return adapter;
            try {
                Object.defineProperty(adapter, 'info', {get: () => fakeInfo, configurable: true});
            } catch (e) {}
            if (typeof adapter.requestAdapterInfo === 'function') {
                adapter.requestAdapterInfo = function() { return Promise.resolve(fakeInfo); };
            }
            return adapter;
        });
    };
})();
// __BEGIN_CHROME_ONLY__
(function() {
    const brands = [
        {brand: "Not A(Brand", version: "8"},
        {brand: "Chromium", version: "__CHROME_MAJOR__"},
        {brand: "Google Chrome", version: "__CHROME_MAJOR__"},
    ];
    const fullVersionList = [
        {brand: "Not A(Brand", version: "8.0.0.0"},
        {brand: "Chromium", version: "__CHROME_MAJOR__.0.0.0"},
        {brand: "Google Chrome", version: "__CHROME_MAJOR__.0.0.0"},
    ];
    function makeUAD(mobile, platformStr) {
        const data = {
            brands: brands,
            mobile: mobile,
            platform: platformStr,
            toJSON() { return {brands: brands, mobile: mobile, platform: platformStr}; },
            getHighEntropyValues(hints) {
                return Promise.resolve({
                    architecture: "x86",
                    bitness: "64",
                    model: "",
                    platformVersion: "15.0.0",
                    uaFullVersion: "__CHROME_MAJOR__.0.0.0",
                    fullVersionList: fullVersionList,
                    wow64: false,
                });
            },
        };
        return data;
    }
    const isMobile = __MAX_TOUCH__ > 0;
    Object.defineProperty(navigator, 'userAgentData', {
        get: () => makeUAD(isMobile, 'Windows'),
        configurable: true,
    });
})();
// __END_CHROME_ONLY__
Object.defineProperty(navigator, 'webdriver', {
    get: () => false,
    configurable: true,
});
// __BEGIN_SAFARI_ONLY__
delete window.chrome;
Object.defineProperty(window, 'chrome', {
    get: () => undefined,
    configurable: true,
});
if ('userAgentData' in navigator) {
    delete navigator.userAgentData;
}
for (const name of ['connection', 'getBattery', 'bluetooth', 'usb']) {
    if (name in navigator) {
        Object.defineProperty(navigator, name, {
            get: () => undefined,
            configurable: true,
        });
    }
}
if (typeof speechSynthesis !== 'undefined') {
    const origGetVoices = speechSynthesis.getVoices;
    speechSynthesis.getVoices = function() {
        const voices = origGetVoices.call(this);
        if (voices.length === 0) {
            return [{name: 'Samantha', lang: 'en-US', localService: true, voiceURI: 'Samantha', default: true}];
        }
        return voices;
    };
}
// __END_SAFARI_ONLY__
if (navigator.mediaDevices) {
    navigator.mediaDevices.enumerateDevices = function() {
        return Promise.resolve([]);
    };
}
if ('vibrate' in navigator) {
    Object.defineProperty(navigator, 'vibrate', {
        get: () => undefined,
        configurable: true,
    });
}
if (typeof SpeechRecognition !== 'undefined') {
    Object.defineProperty(window, 'SpeechRecognition', {
        get: () => undefined,
        configurable: true,
    });
}
for (const name of ['keyboard', 'serial', 'hid', 'presentation']) {
    if (name in navigator) {
        Object.defineProperty(navigator, name, {
            get: () => undefined,
            configurable: true,
        });
    }
}
"""


def _strip_section(script: str, tag: str) -> str:
    """Remove the part of a script between its BEGIN and END markers for a tag."""
    pattern = re.compile(
        rf"// __BEGIN_{re.escape(tag)}__.*?// __END_{re.escape(tag)}__\n?",
        re.DOTALL,
    )
    return pattern.sub("", script)


def _build_evasion_script(browser_type: str = "chromium", profile=None) -> str:
    """Fingerprint evasion JS whose values agree with a profile.
    @param browser_type str - chromium gets canvas and WebRTC protection from its launch flags instead
    @param profile FingerprintProfile - random when omitted
    """
    profile = profile or build_profile()
    is_mac = profile.vendor.startswith("Apple")
    values = {
        "RENDERER": profile.webgl_renderer,
        "HARDWARE_CONCURRENCY": profile.hardware_concurrency,
        "DEVICE_MEMORY": profile.device_memory,
        "VENDOR": profile.vendor,
        "PLATFORM": profile.platform,
        "WEBGL_VENDOR": profile.webgl_vendor,
        "VIEWPORT_W": profile.viewport["width"],
        "VIEWPORT_H": profile.viewport["height"],
        "OUTER_DX": 16,
        "OUTER_DY": 88,
        "SCREEN_Y": 25 if is_mac else 0,
        "AVAIL_DY": 25 if is_mac else 40,
        "AVAIL_TOP": 25 if is_mac else 0,
        "CHROME_MAJOR": chrome_major(profile.user_agent),
        "MAX_TOUCH": profile.max_touch_points,
        "GPU_VENDOR_LC": "apple" if is_mac else profile.webgl_vendor.lower() if profile.max_touch_points else "nvidia",
        "GPU_ARCH": re.sub(r"[^a-z0-9]+", "-", profile.webgl_renderer.lower()).strip("-"),
    }
    script = fill_script(_FINGERPRINT_EVASION_JS, **values)
    script = _strip_section(script, "CHROME_ONLY" if is_mac else "SAFARI_ONLY")
    if browser_type == "chromium":
        script = _strip_section(script, "CANVAS_NOISE")
        script = _strip_section(script, "WEBRTC_BLOCK")
    return script


async def _apply_stealth(context: BrowserContext) -> None:
    try:
        from playwright_stealth import Stealth

        await Stealth().apply_stealth_async(context)
    except ImportError:
        logger.debug("playwright_stealth_not_installed")


SHADOW_DOM_FLATTEN_JS = """
(function flattenShadowDOM(root) {
    const elements = root.querySelectorAll('*');
    for (const el of elements) {
        if (el.shadowRoot) {
            const shadowContent = el.shadowRoot.innerHTML;
            const wrapper = document.createElement('div');
            wrapper.setAttribute('data-shadow-root', 'true');
            wrapper.innerHTML = shadowContent;
            el.appendChild(wrapper);
            flattenShadowDOM(wrapper);
        }
    }
})(document);
"""
IFRAME_INLINE_JS = """
(function inlineIframes() {
    const iframes = document.querySelectorAll('iframe');
    for (const iframe of iframes) {
        try {
            const doc = iframe.contentDocument || iframe.contentWindow?.document;
            if (doc) {
                const wrapper = document.createElement('div');
                wrapper.setAttribute('data-iframe-src', iframe.src || '');
                wrapper.innerHTML = doc.body ? doc.body.innerHTML : '';
                iframe.parentNode.insertBefore(wrapper, iframe);
                iframe.remove();
            }
        } catch(crossOriginError) {}
    }
})();
"""
OVERLAY_REMOVAL_JS = """
(function removeOverlays() {
    const selectors = [
        '[class*="cookie"]', '[id*="cookie"]',
        '[class*="consent"]', '[id*="consent"]',
        '[class*="modal"]', '[id*="modal"]',
        '[class*="overlay"]', '[id*="overlay"]',
        '[class*="popup"]', '[id*="popup"]',
        '[class*="banner"]', '[id*="banner"]',
        '[class*="gdpr"]', '[id*="gdpr"]',
        '[class*="newsletter"]', '[id*="newsletter"]',
    ];
    for (const sel of selectors) {
        for (const el of document.querySelectorAll(sel)) {
            const style = window.getComputedStyle(el);
            const isOverlay = style.position === 'fixed' || style.position === 'sticky'
                || style.zIndex > 999;
            if (isOverlay) {
                el.remove();
            }
        }
    }
    for (const el of document.querySelectorAll('*')) {
        const style = window.getComputedStyle(el);
        if ((style.position === 'fixed' || style.position === 'sticky')
            && parseInt(style.zIndex) > 9999
            && el.tagName !== 'HEADER') {
            el.remove();
        }
    }
    document.body.style.overflow = 'auto';
    document.documentElement.style.overflow = 'auto';
})();
"""
SCROLL_TO_BOTTOM_JS = """
(async () => {
    const delay = ms => new Promise(r => setTimeout(r, ms));
    let prevHeight = 0;
    let attempts = 0;
    const maxAttempts = 30;
    while (attempts < maxAttempts) {
        window.scrollTo(0, document.body.scrollHeight);
        await delay(800);
        const newHeight = document.body.scrollHeight;
        if (newHeight === prevHeight) {
            attempts++;
            if (attempts >= 3) break;
        } else {
            attempts = 0;
        }
        prevHeight = newHeight;
    }
    window.scrollTo(0, 0);
})();
"""
_AD_TRACKER_DOMAINS = frozenset(
    {
        "doubleclick.net",
        "adservice.google.com",
        "googlesyndication.com",
        "googletagservices.com",
        "googletagmanager.com",
        "google-analytics.com",
        "googleadservices.com",
        "analytics.google.com",
        "adsystem.com",
        "adnxs.com",
        "ads-twitter.com",
        "facebook.net",
        "fbcdn.net",
        "amazon-adsystem.com",
        "hotjar.com",
        "clarity.ms",
        "newrelic.com",
        "nr-data.net",
        "sentry.io",
        "segment.com",
        "mixpanel.com",
        "quantserve.com",
        "scorecardresearch.com",
        "criteo.com",
        "outbrain.com",
        "taboola.com",
    }
)
BLOCKED_MEDIA_TYPES = frozenset({"image", "media", "font"})


async def _route_handler(route, request=None):
    """Block requests to ad and tracker domains and to private addresses."""
    req = route.request
    try:
        hostname = urlparse(req.url).hostname or ""
    except Exception:
        hostname = ""
    if any(hostname == d or hostname.endswith("." + d) for d in _AD_TRACKER_DOMAINS):
        return await route.abort()
    if not await _request_is_public(req):
        logger.warning("browser_request_blocked_ssrf", host=hostname)
        return await route.abort()
    return await route.continue_()


_PUBLIC_HOST_TTL_S = 60.0
_public_hosts: dict[str, float] = {}


async def _request_is_public(req) -> bool:
    """SSRF guard for requests the page makes itself (script navigations, frames, XHR)."""
    try:
        parsed = urlparse(req.url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return parsed.scheme != "file"
    host = parsed.netloc.rsplit("@", 1)[-1]
    now = time.monotonic()
    if _public_hosts.get(host, 0.0) > now:
        return True
    try:
        await assert_public_url(req.url, target=False)
    except SSRFError:
        return False
    if len(_public_hosts) >= 2000:
        _public_hosts.clear()
    _public_hosts[host] = now + _PUBLIC_HOST_TTL_S
    return True


_CF_CHALLENGE_RE = re.compile(r"^https?://challenges\.cloudflare\.com/cdn-cgi/challenge-platform/.*")


def frame_allowed(url: str) -> bool:
    """Whether a page may show a frame to the caller's key; challenge widgets always may."""
    return bool(_CF_CHALLENGE_RE.match(url)) or access.allows(url)


async def assert_public_page(page, response=None) -> None:
    """Refuse a page that ended up on a private address, or shows a frame from one.
    @param response Response - its server is checked too; leave it out when a proxy is the peer
    """
    frames = getattr(page, "frames", None)
    urls = (page.url, *(frame.url for frame in frames)) if isinstance(frames, list) else (page.url,)
    for shown in {url for url in urls if isinstance(url, str) and url.startswith(("http://", "https://"))}:
        await assert_public_url(shown, target=shown == page.url or not frame_allowed(shown))
    if response is not None:
        await assert_public_server(response, page.url)


class KeyRequestGuard:
    def __init__(self, target):
        """Keep a page's frames, and once the caller has run a script in it everything it loads, within the domain limits of the caller's key."""
        self.target = target
        self._key = access.current()
        self._scripted = False

    @classmethod
    async def attach(cls, page, *, private: bool) -> KeyRequestGuard | None:
        """Guard a page; None when the caller has no domain limits.
        @param private bool - the page's context is the caller's own, so guard its popups too
        """
        if access.domain_limits() is None:
            return None
        guard = cls(page.context if private else page)
        await guard.target.route("**/*", guard.handle)
        return guard

    def before_actions(self, actions: list) -> None:
        self._scripted = self._scripted or any(action.type == "execute_js" for action in actions)

    def _refuses(self, request) -> bool:
        if not request.url.startswith(("http://", "https://")):
            return False
        with access.acting_as(self._key):
            if frame_allowed(request.url):
                return False
        if not request.is_navigation_request():
            return self._scripted
        try:
            return request.frame.parent_frame is not None
        except Exception:
            return False

    async def handle(self, route, request=None) -> None:
        """Route handler that drops refused requests and leaves the rest to the other handlers."""
        if self._refuses(route.request):
            await route.abort()
        else:
            await route.fallback()


def _detect_cloudflare(html: str) -> str | None:
    """Cloudflare challenge type of a page.
    @return str | None - non-interactive, managed, interactive or embedded_turnstile
    """
    if not html:
        return None
    for ctype in ("non-interactive", "managed", "interactive"):
        if f"cType: '{ctype}'" in html or f'cType: "{ctype}"' in html:
            return ctype
    if "challenges.cloudflare.com/turnstile" in html:
        return "embedded_turnstile"
    return None


_CF_BOX_SELECTOR = "#cf_turnstile div, #cf-turnstile div, .turnstile>div>div"
_CF_INTERSTITIAL_BOX_SELECTOR = ".main-content p+div>div>div"


async def _cf_page_content(page) -> str:
    """HTML of the page, or an empty string while it cannot be read."""
    try:
        return await page.content()
    except Exception:
        return ""


async def _cf_is_solved(page) -> bool:
    return "<title>Just a moment...</title>" not in await _cf_page_content(page)


async def solve_cloudflare(page, *, max_retries: int = 2, max_seconds: float | None = None) -> bool:
    """Try to solve the Cloudflare Turnstile challenge on a page.
    @param max_seconds float - wall-clock limit; use it rather than cancelling, which leaks a pending Playwright call
    @return bool - True once the real page is showing
    """
    deadline = (time.monotonic() + max_seconds) if max_seconds else None

    def _expired() -> bool:
        return deadline is not None and time.monotonic() > deadline

    await reached_state(page, "networkidle", 5_000)
    cf_type = _detect_cloudflare(await _cf_page_content(page))
    if cf_type is None:
        return False
    logger.info("cf_challenge_detected", cf_type=cf_type)
    for attempt in range(max_retries + 1):
        if _expired():
            return False
        if cf_type == "non-interactive":
            for _wait_iter in range(30):
                if _expired():
                    return False
                if await _cf_is_solved(page):
                    break
                try:
                    await page.wait_for_timeout(1_000)
                    await page.wait_for_load_state("load", timeout=5_000)
                except Exception:
                    break
            if await _cf_is_solved(page):
                return True
            if attempt == max_retries:
                return False
            await asyncio.sleep(2)
            continue
        try:
            if cf_type != "embedded_turnstile":
                while "Verifying you are human." in await _cf_page_content(page):
                    if _expired():
                        return False
                    await page.wait_for_timeout(500)
            outer_box = None
            cf_frame = next((frame for frame in page.frames if _CF_CHALLENGE_RE.match(frame.url or "")), None)
            if cf_frame is not None:
                await page.wait_for_load_state("load", timeout=5_000)
                if cf_type != "embedded_turnstile":
                    frame_el = await cf_frame.frame_element()
                    for _ in range(20):
                        if await frame_el.is_visible():
                            break
                        await page.wait_for_timeout(500)
                frame_el = await cf_frame.frame_element()
                outer_box = await frame_el.bounding_box()
            if not outer_box:
                if await _cf_is_solved(page):
                    return True
                box_sel = _CF_BOX_SELECTOR if cf_type == "embedded_turnstile" else _CF_INTERSTITIAL_BOX_SELECTOR
                try:
                    outer_box = await page.locator(box_sel).last.bounding_box(timeout=3_000)
                except Exception:
                    pass
            if not outer_box:
                if attempt == max_retries:
                    return False
                await asyncio.sleep(2)
                continue
            x = outer_box["x"] + random.randint(26, 28)
            y = outer_box["y"] + random.randint(25, 27)
            if settings.humanize_interactions:
                from pawgrab.engine.humanize import human_click

                await human_click(page, x, y)
            else:
                await page.mouse.click(x, y, delay=random.randint(100, 200), button="left")
            await reached_state(page, "networkidle", 10_000)
            if cf_type != "embedded_turnstile":
                for _ in range(100):
                    if await _cf_is_solved(page):
                        break
                    await page.wait_for_timeout(100)
            await page.wait_for_load_state("load", timeout=5_000)
            if await _cf_is_solved(page):
                return True
            logger.debug("cf_still_present_retrying", attempt=attempt)
        except Exception:
            logger.debug("cf_solve_attempt_failed", attempt=attempt)
        if attempt < max_retries:
            await asyncio.sleep(2)
    return False


_PAGE_RESET_JS = """
(async () => {
    try { window.stop(); } catch(e) {}
    try { localStorage.clear(); } catch(e) {}
    try { sessionStorage.clear(); } catch(e) {}
    try {
        const dbs = await indexedDB.databases();
        for (const db of dbs) { indexedDB.deleteDatabase(db.name); }
    } catch(e) {}
})();
"""


class PoolMetrics:
    __slots__ = (
        "total_acquires",
        "total_releases",
        "total_recycles",
        "total_cold_creates",
        "recycle_failures",
        "_acquire_times",
        "_last_reset",
    )

    def __init__(self):
        self.total_acquires: int = 0
        self.total_releases: int = 0
        self.total_recycles: int = 0
        self.total_cold_creates: int = 0
        self.recycle_failures: int = 0
        self._acquire_times: list[float] = []
        self._last_reset = time.monotonic()

    def record_acquire(self, duration_ms: float) -> None:
        self.total_acquires += 1
        self._acquire_times.append(duration_ms)
        if len(self._acquire_times) > 1000:
            self._acquire_times = self._acquire_times[-500:]

    @property
    def avg_acquire_ms(self) -> float:
        if not self._acquire_times:
            return 0.0
        return sum(self._acquire_times) / len(self._acquire_times)

    @property
    def p95_acquire_ms(self) -> float:
        if not self._acquire_times:
            return 0.0
        sorted_times = sorted(self._acquire_times)
        idx = int(len(sorted_times) * 0.95)
        return sorted_times[min(idx, len(sorted_times) - 1)]

    def snapshot(self) -> dict:
        return {
            "total_acquires": self.total_acquires,
            "total_releases": self.total_releases,
            "total_recycles": self.total_recycles,
            "total_cold_creates": self.total_cold_creates,
            "recycle_failures": self.recycle_failures,
            "avg_acquire_ms": round(self.avg_acquire_ms, 2),
            "p95_acquire_ms": round(self.p95_acquire_ms, 2),
            "uptime_seconds": round(time.monotonic() - self._last_reset, 1),
        }


_SESSION_IDLE_S = 1800.0
_SESSION_REAP_INTERVAL_S = 60.0


class BrowserPool:
    def __init__(self, pool_size: int | None = None, browser_type: str | None = None):
        self._pool_size = pool_size or settings.browser_pool_size
        self._browser_type = browser_type or settings.browser_type
        self._cdp_url = settings.browser_cdp_url.strip()
        self._browser: Browser | None = None
        self._pages: asyncio.Queue[Page] = asyncio.Queue()
        self._playwright = None
        self._started = False
        self._degraded = False
        self._start_failed = False
        self._user_data_dir: str | None = None
        self._persistent_ctx: BrowserContext | None = None
        self._proxy_browser: Browser | None = None
        self._proxy_browser_lock = asyncio.Lock()
        self.metrics = PoolMetrics()
        self._session_contexts: dict[str, BrowserContext] = {}
        self._session_dirs: dict[str, str] = {}
        self._session_last_used: dict[str, float] = {}
        self._session_lock = asyncio.Lock()
        self._session_pages: dict[Page, str] = {}
        self._session_reaper: asyncio.Task | None = None
        self._trace_dir: str | None = None
        self._egress: EgressFilter | None = None

    def _context_kwargs(
        self,
        proxy_url: str | None = None,
        geolocation: dict[str, float] | None = None,
        profile=None,
        geo=None,
    ) -> dict:
        """Common context and launch options for a stealth session.
        @param profile FingerprintProfile - random when omitted
        @param geo ProxyGeo - proxy exit location; overrides the profile's timezone and locale
        """
        profile = profile or build_profile()
        place = geo or profile
        viewport = dict(profile.viewport)
        extra = {"Accept": ACCEPT_HTML, "Accept-Language": place.accept_language}
        if profile.platform == "Win32":
            extra |= client_hints(profile.user_agent, "Windows")
        kwargs: dict = dict(
            user_agent=profile.user_agent,
            locale=place.locale,
            timezone_id=place.timezone,
            viewport=viewport,
            screen=dict(viewport),
            extra_http_headers=extra,
            color_scheme="dark",
            device_scale_factor=2,
            is_mobile=False,
            has_touch=False,
            service_workers="allow",
            ignore_https_errors=True,
            permissions=["geolocation"],
        )
        if proxy_url:
            kwargs["proxy"] = _proxy_settings(proxy_url)
        if geolocation is None and geo is not None:
            geolocation = {"latitude": geo.latitude, "longitude": geo.longitude, "accuracy": 100}
        if geolocation:
            kwargs["geolocation"] = {
                "latitude": geolocation.get("latitude", 0),
                "longitude": geolocation.get("longitude", 0),
                "accuracy": geolocation.get("accuracy", 100),
            }
        return kwargs

    async def _new_stealth_page(self) -> Page:
        """Open a page in the shared context, or in one of its own when there is none."""
        if self._persistent_ctx is not None:
            return await self._persistent_ctx.new_page()
        assert self._browser is not None
        profile = build_profile(settings.fingerprint_seed or None)
        return await self._page_in_new_context(self._browser, self._context_kwargs(profile=profile), profile)

    async def _page_in_new_context(self, browser: Browser, ctx_kwargs: dict, profile, extra_script: str | None = None) -> Page:
        """Open a page in its own context, closing the context if the setup is interrupted."""
        ctx = await browser.new_context(**ctx_kwargs)
        try:
            await self._prepare_context(ctx, profile)
            if extra_script and settings.stealth_mode:
                await ctx.add_init_script(extra_script)
            return await ctx.new_page()
        except BaseException:
            await close_quietly(ctx)
            raise

    async def _prepare_context(self, ctx: BrowserContext, profile) -> None:
        if settings.stealth_mode:
            await _apply_stealth(ctx)
            await ctx.add_init_script(_build_evasion_script(browser_type=self._browser_type, profile=profile))
        await ctx.route("**/*", _route_handler)

    def _launch_options(self, *, own_proxy: bool = False) -> dict:
        """Browser launch options.
        @param own_proxy bool - the context brings its own proxy, so bypass the egress filter
        """
        options: dict = {"headless": True}
        proxied = own_proxy or self._egress is not None
        if self._browser_type == "chromium":
            options["channel"] = settings.browser_channel or None
            options["args"] = [a for a in _STEALTH_CHROMIUM_ARGS if not (proxied and a == "--no-proxy-server")]
            options["ignore_default_args"] = list(_HARMFUL_DEFAULT_ARGS)
        if self._egress is not None and not own_proxy:
            options["proxy"] = {"server": self._egress.url}
        return options

    @property
    def filters_egress(self) -> bool:
        """Whether connections are checked as they are made, which hides the real peer address."""
        return self._egress is not None

    def _launcher(self):
        return getattr(self._playwright, self._browser_type if self._browser_type in ("firefox", "webkit") else "chromium")

    @property
    def _cdp(self) -> bool:
        """Whether to use an external Chromium over CDP; other browser types always launch locally."""
        return bool(self._cdp_url) and self._browser_type == "chromium"

    async def _connect_cdp(self) -> Browser:
        browser = await self._playwright.chromium.connect_over_cdp(
            self._cdp_url,
            timeout=settings.browser_cdp_timeout_ms,
        )
        logger.info("browser_cdp_connected", endpoint=_redact_endpoint(self._cdp_url))
        return browser

    async def _ensure_proxy_browser(self) -> Browser:
        """The browser for isolated contexts, launched on first use; over CDP the connected one."""
        if self._cdp:
            if self._browser is None:
                self._browser = await self._connect_cdp()
            return self._browser
        async with self._proxy_browser_lock:
            if self._proxy_browser is None or not self._proxy_browser.is_connected():
                self._proxy_browser = await self._launcher().launch(**self._launch_options())
            return self._proxy_browser

    async def start(self):
        if self._started:
            return
        try:
            await self._start()
            self._start_failed = False
        except BaseException:
            self._start_failed = True
            await self._teardown()
            raise

    async def _start(self):
        self._playwright = await async_playwright().start()
        if not self._cdp and guards_private_addresses():
            self._egress = EgressFilter()
            await self._egress.start()
        if self._browser_type == "chromium":
            await self._open_persistent_context()
        else:
            self._browser = await self._launcher().launch(**self._launch_options())
        for _ in range(self._pool_size):
            await self._pages.put(await self._new_stealth_page())
        self._started = True
        logger.info(
            "browser_pool_started",
            size=self._pool_size,
            browser=self._browser_type,
            stealth=settings.stealth_mode,
        )

    async def _open_persistent_context(self) -> None:
        """Open the context every pooled page shares, over CDP or in a local profile."""
        profile = build_profile(settings.fingerprint_seed or None)
        ctx_kwargs = self._context_kwargs(profile=profile)
        ctx_kwargs.pop("permissions", None)
        if self._cdp:
            self._browser = await self._connect_cdp()
            self._persistent_ctx = await self._browser.new_context(**ctx_kwargs)
        else:
            self._user_data_dir = tempfile.mkdtemp(prefix="pawgrab_chrome_")
            self._persistent_ctx = await self._launcher().launch_persistent_context(
                self._user_data_dir,
                **self._launch_options(),
                **ctx_kwargs,
            )
        await self._prepare_context(self._persistent_ctx, profile)
        try:
            await self._persistent_ctx.grant_permissions(["geolocation", "notifications"])
        except Exception:
            pass

    def stats(self) -> dict:
        return {
            "status": "active",
            "pool_size": self._pool_size,
            "pages_available": self._pages.qsize(),
            "degraded": self._degraded,
            "active_sessions": len(self._session_contexts),
            **self.metrics.snapshot(),
        }

    def _is_shared(self, page: Page) -> bool:
        """Whether a page lives in the context all pooled pages share."""
        return self._persistent_ctx is not None and page.context == self._persistent_ctx

    async def _close_page(self, page: Page) -> None:
        """Close a page, and its context too unless pooled pages share it."""
        await close_quietly(page if self._is_shared(page) else page.context)

    async def replace_with_proxied_page(
        self,
        old_page: Page,
        proxy_url: str,
        geolocation: dict[str, float] | None = None,
    ) -> Page:
        await self._close_page(old_page)
        return await self.new_isolated_page(proxy_url=proxy_url, geolocation=geolocation)

    async def new_isolated_page(
        self,
        *,
        proxy_url: str | None = None,
        geolocation: dict[str, float] | None = None,
        storage_state: dict | None = None,
        emulation=None,
    ) -> Page:
        """Open a page in a fresh context, so caller cookies never reach the shared jar; free it with release_isolated_page."""
        browser = await self._ensure_proxy_browser()
        profile = build_profile(settings.fingerprint_seed or None)
        if proxy_url and self._cdp:
            logger.warning("browser_cdp_proxy_ignored", endpoint=_redact_endpoint(self._cdp_url))
            proxy_url = None
        geo = await resolve_proxy_geo(proxy_url) if proxy_url else None
        original = profile
        profile = emulation.identity(profile) if emulation else profile
        ctx_kwargs = self._context_kwargs(proxy_url=proxy_url, geolocation=geolocation, profile=profile, geo=geo)
        if storage_state:
            ctx_kwargs["storage_state"] = storage_state
        if emulation:
            ctx_kwargs |= emulation.context_options(original, browser_type=self._browser_type)
            ctx_kwargs["extra_http_headers"] |= emulation.client_hints(profile)
        return await self._page_in_new_context(browser, ctx_kwargs, profile, emulation.init_script(original) if emulation else None)

    async def release_isolated_page(self, page: Page) -> None:
        """Close an isolated page together with its context."""
        await close_quietly(page.context)

    async def _mint_page(self) -> Page:
        """Open a page on demand when the pool has none to give."""
        try:
            page = await self._new_stealth_page()
        except Exception:
            page = await self.new_isolated_page()
        self._degraded = False
        return page

    async def acquire(self, timeout: float = 30.0) -> Page:
        if self._start_failed:
            raise RuntimeError("Browser pool failed to start")
        t0 = time.monotonic()
        if self._degraded and self._pages.empty():
            timeout = 0
        try:
            page = await asyncio.wait_for(self._pages.get(), timeout=timeout)
            while page.is_closed() is True:
                page = self._pages.get_nowait()
        except asyncio.QueueEmpty:
            page = await self._mint_page()
        except TimeoutError:
            logger.warning("browser_pool_acquire_timeout_minting_page")
            page = await self._mint_page()
        self.metrics.record_acquire((time.monotonic() - t0) * 1000)
        return page

    async def _recycle_page(self, page: Page) -> Page | None:
        """Reset a shared-context page to about:blank instead of replacing it.
        @return Page | None - None when the page cannot be reused
        """
        if not settings.browser_standby_recycle or not self._is_shared(page):
            return None
        ctx, site = page.context, site_of(urlparse(str(page.url)).hostname or "")
        try:
            try:
                await asyncio.wait_for(page.evaluate(_PAGE_RESET_JS), timeout=2.0)
            except Exception:
                pass
            await page.goto("about:blank", timeout=5_000)
            if self._pages.qsize() >= self._pool_size - 1:
                await ctx.clear_cookies()
            elif site:
                await ctx.clear_cookies(domain=re.compile(rf"(^|\.){re.escape(site)}$"))
            self.metrics.total_recycles += 1
            return page
        except Exception:
            self.metrics.recycle_failures += 1
            await close_quietly(page)
            return None

    async def release(self, page: Page):
        self.metrics.total_releases += 1
        stopped = not self._persistent_ctx and not self._browser
        if self._degraded or stopped or self._pages.qsize() >= self._pool_size:
            await self._close_page(page)
            return
        recycled = await self._recycle_page(page)
        if recycled is not None:
            await self._pages.put(recycled)
            return
        await self._close_page(page)
        for _ in range(2):
            try:
                await self._pages.put(await self._new_stealth_page())
                self.metrics.total_cold_creates += 1
                return
            except Exception as exc:
                logger.warning("page_creation_failed", error=str(exc))
        logger.error("page_creation_failed_pool_degraded")
        self._degraded = True

    async def acquire_session_page(self, session_id: str, proxy_url: str | None = None) -> Page:
        """Open a page in the session's own context.
        @param proxy_url str - used only when the context is created: a session keeps one exit address
        """
        t0 = time.monotonic()
        ctx = await self._session_context(session_id, proxy_url)
        if self._session_reaper is None or self._session_reaper.done():
            self._session_reaper = asyncio.create_task(self._reap_idle_sessions())
        try:
            page = await ctx.new_page()
        except Exception:
            if self._session_contexts.get(session_id) is ctx:
                await self.close_session(session_id)
            page = await (await self._session_context(session_id, proxy_url)).new_page()
        self._session_pages[page] = session_id
        self.metrics.record_acquire((time.monotonic() - t0) * 1000)
        return page

    async def _session_context(self, session_id: str, proxy_url: str | None) -> BrowserContext:
        async with self._session_lock:
            ctx = self._session_contexts.get(session_id)
            if ctx is None:
                await self._evict_idle_sessions()
                session_profile = build_profile(settings.fingerprint_seed or session_id)
                if self._cdp:
                    proxy_url = None
                geo = await resolve_proxy_geo(proxy_url) if proxy_url else None
                ctx_kwargs = self._context_kwargs(proxy_url=proxy_url, profile=session_profile, geo=geo)
                ctx_kwargs.pop("permissions", None)
                if self._cdp:
                    browser = await self._ensure_proxy_browser()
                    ctx = await browser.new_context(**ctx_kwargs)
                elif self._browser_type == "chromium":
                    user_data_dir = tempfile.mkdtemp(prefix=f"pawgrab_session_{session_id[:8]}_")
                    try:
                        ctx = await self._launcher().launch_persistent_context(
                            user_data_dir,
                            **self._launch_options(own_proxy=bool(proxy_url)),
                            **ctx_kwargs,
                        )
                    except BaseException:
                        shutil.rmtree(user_data_dir, ignore_errors=True)
                        raise
                    self._session_dirs[session_id] = user_data_dir
                else:
                    if self._browser is None:
                        self._browser = await self._launcher().launch(**self._launch_options())
                    ctx = await self._browser.new_context(**ctx_kwargs)
                try:
                    await self._prepare_context(ctx, session_profile)
                except BaseException:
                    await close_quietly(ctx)
                    shutil.rmtree(self._session_dirs.pop(session_id, ""), ignore_errors=True)
                    raise
                self._session_contexts[session_id] = ctx
                logger.info("session_context_created", session_id=session_id)
            self._session_last_used[session_id] = time.monotonic()
            return ctx

    async def _evict_idle_sessions(self) -> None:
        """Close the least recently used sessions at the cap, those with an open page last; the caller holds the session lock."""
        while len(self._session_contexts) >= settings.browser_max_sessions:
            busy = set(self._session_pages.values())
            oldest = min(self._session_contexts, key=lambda s: (s in busy, self._session_last_used.get(s, 0.0)))
            await self.close_session(oldest)

    async def _reap_idle_sessions(self) -> None:
        """Close sessions nobody has used for a while; ends when none are left."""
        while self._session_contexts:
            await asyncio.sleep(_SESSION_REAP_INTERVAL_S)
            async with self._session_lock:
                cutoff = time.monotonic() - _SESSION_IDLE_S
                busy = set(self._session_pages.values())
                for sid in [s for s in self._session_contexts if s not in busy and self._session_last_used.get(s, 0.0) < cutoff]:
                    await self.close_session(sid)

    async def release_session_page(self, page: Page) -> None:
        session_id = self._session_pages.pop(page, None)
        if session_id in self._session_contexts:
            self._session_last_used[session_id] = time.monotonic()
        await close_quietly(page)

    async def close_session(self, session_id: str) -> None:
        ctx = self._session_contexts.pop(session_id, None)
        self._session_last_used.pop(session_id, None)
        if ctx:
            await close_quietly(ctx)
        shutil.rmtree(self._session_dirs.pop(session_id, ""), ignore_errors=True)
        logger.info("session_context_closed", session_id=session_id)

    async def start_trace(self, context: BrowserContext, *, name: str = "trace") -> None:
        if self._trace_dir is None:
            self._trace_dir = tempfile.mkdtemp(prefix="pawgrab_traces_")
        try:
            await context.tracing.start(
                screenshots=True,
                snapshots=True,
                sources=False,
            )
            logger.debug("trace_started", name=name)
        except Exception as exc:
            logger.warning("trace_start_failed", error=str(exc))

    async def stop_trace(self, context: BrowserContext, *, name: str = "trace") -> str | None:
        if self._trace_dir is None:
            return None
        trace_path = os.path.join(self._trace_dir, f"{name}_{int(time.time() * 1000)}.zip")
        try:
            await context.tracing.stop(path=trace_path)
            logger.info("trace_saved", path=trace_path, name=name)
            return trace_path
        except Exception as exc:
            logger.warning("trace_stop_failed", error=str(exc))
            return None

    async def stop(self):
        if not self._started:
            return
        await self._teardown()

    async def _teardown(self):
        if self._session_reaper is not None:
            self._session_reaper.cancel()
            await asyncio.wait({self._session_reaper})
            self._session_reaper = None
        for sid in list(self._session_contexts):
            await self.close_session(sid)
        while not self._pages.empty():
            await close_quietly(self._pages.get_nowait())
        if self._persistent_ctx:
            await close_quietly(self._persistent_ctx)
            self._persistent_ctx = None
        if self._proxy_browser:
            await close_quietly(self._proxy_browser)
            self._proxy_browser = None
        if self._browser:
            await close_quietly(self._browser)
            self._browser = None
        if self._playwright:
            await self._playwright.stop()
            self._playwright = None
        if self._egress is not None:
            await self._egress.stop()
            self._egress = None
        if self._user_data_dir:
            shutil.rmtree(self._user_data_dir, ignore_errors=True)
            self._user_data_dir = None
        if self._trace_dir:
            shutil.rmtree(self._trace_dir, ignore_errors=True)
            self._trace_dir = None
        self._started = False
        logger.info("browser_pool_stopped", **self.metrics.snapshot())
