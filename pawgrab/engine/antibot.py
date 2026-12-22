from __future__ import annotations

import random
import re
from dataclasses import dataclass

from pawgrab.engine.fingerprint import SAFARI_UA_TEMPLATE, SAFARI_VERSIONS

_CHALLENGE_SCAN_BYTES = 15_000


@dataclass(frozen=True, slots=True)
class _ChallengeRule:
    body_pattern: re.Pattern[str]
    status_codes: frozenset[int] | None = None
    server_prefix: str | None = None


@dataclass(frozen=True, slots=True)
class ChallengeDetection:
    detected: bool
    challenge_type: str | None = None
    detail: str | None = None


_RULES = {
    "cloudflare_js": _ChallengeRule(
        status_codes=frozenset({403, 429, 503}),
        server_prefix="cloudflare",
        body_pattern=re.compile(r"cdn-cgi/challenge-platform/\S+orchestrate/jsch/v1", re.I),
    ),
    "cloudflare_managed": _ChallengeRule(
        status_codes=frozenset({403, 503}),
        server_prefix="cloudflare",
        body_pattern=re.compile(r"cdn-cgi/challenge-platform/\S+orchestrate/(captcha|managed)/v1", re.I),
    ),
    "cloudflare_turnstile": _ChallengeRule(
        status_codes=frozenset({403, 503}),
        body_pattern=re.compile(r"challenges\.cloudflare\.com/turnstile", re.I),
    ),
    "cloudflare_interstitial": _ChallengeRule(
        status_codes=frozenset({403, 503}),
        server_prefix="cloudflare",
        body_pattern=re.compile(r"Just a moment\.\.\.", re.I),
    ),
    "recaptcha": _ChallengeRule(
        body_pattern=re.compile(r"(google\.com/recaptcha|g-recaptcha|grecaptcha)", re.I),
    ),
    "hcaptcha": _ChallengeRule(
        body_pattern=re.compile(r"(hcaptcha\.com|h-captcha)", re.I),
    ),
    "aws_waf": _ChallengeRule(
        status_codes=frozenset({403, 405}),
        body_pattern=re.compile(r"(awswaf|aws-waf-token|captcha\.awswaf\.com)", re.I),
    ),
    "akamai": _ChallengeRule(
        status_codes=frozenset({403, 429, 503}),
        body_pattern=re.compile(r"(/_sec/cp_challenge|akamai.*bot.*manager|akam/\d+/)", re.I),
    ),
    "imperva": _ChallengeRule(
        status_codes=frozenset({403, 429}),
        body_pattern=re.compile(r"(incapsula|visid_incap|_incap_ses|reese84)", re.I),
    ),
    "datadome": _ChallengeRule(
        status_codes=frozenset({403}),
        body_pattern=re.compile(r"(datadome\.co|dd\.js|api\.datadome\.co)", re.I),
    ),
    "perimeterx": _ChallengeRule(
        status_codes=frozenset({403, 429}),
        body_pattern=re.compile(r"(perimeterx|px-captcha|captcha\.px-cdn\.net|human-challenge)", re.I),
    ),
    "sucuri": _ChallengeRule(
        status_codes=frozenset({403}),
        server_prefix="sucuri",
        body_pattern=re.compile(r"(sucuri\.net|cloudproxy|access denied.*sucuri)", re.I),
    ),
    "meta_refresh": _ChallengeRule(
        body_pattern=re.compile(r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+url=', re.I),
    ),
    "generic_block": _ChallengeRule(
        status_codes=frozenset({403, 429}),
        body_pattern=re.compile(
            r"(bot detected|automated access|Please verify you are (a )?human|unusual traffic from your computer)",
            re.I,
        ),
    ),
}


def detect_challenge(
    status_code: int,
    headers: dict[str, str],
    body: str,
) -> ChallengeDetection:
    """Check a response for a CAPTCHA or anti-bot challenge."""
    server = headers.get("server", headers.get("Server", "")).lower()
    snippet = body[:_CHALLENGE_SCAN_BYTES]
    for name, rule in _RULES.items():
        if rule.status_codes and status_code not in rule.status_codes:
            continue
        if rule.server_prefix and not server.startswith(rule.server_prefix):
            continue
        if rule.body_pattern.search(snippet):
            return ChallengeDetection(
                detected=True,
                challenge_type=name,
                detail=f"Detected {name} challenge (HTTP {status_code})",
            )
    return ChallengeDetection(detected=False)


SAFARI_TARGETS = [
    "safari184",
    "safari180",
    "safari170",
    "safari184_ios",
    "safari180_ios",
    "safari172_ios",
]
CHROME_TARGETS = [
    "chrome136",
    "chrome131",
    "chrome124",
    "chrome123",
]
EDGE_TARGETS = [
    "edge101",
    "edge99",
]


def targets_for_platform(platform: str) -> list[str]:
    """TLS targets matching a fingerprint platform, since sites compare the two."""
    if platform == "windows":
        return CHROME_TARGETS
    return SAFARI_TARGETS


def random_impersonate() -> str:
    """A TLS target: Safari 70% of the time, Chrome 20%, Edge 10%."""
    roll = random.random()
    if roll < 0.70:
        return random.choice(SAFARI_TARGETS)
    if roll < 0.90:
        return random.choice(CHROME_TARGETS)
    return random.choice(EDGE_TARGETS)


def fallback_impersonate(failed_target: str) -> str:
    """A TLS target from another browser family than the one that failed, which changes the whole fingerprint."""
    return random.choice(CHROME_TARGETS if failed_target.startswith("safari") else SAFARI_TARGETS)


def random_user_agent() -> str:
    """A Safari on macOS user agent."""
    return SAFARI_UA_TEMPLATE.format(version=random.choice(SAFARI_VERSIONS))


ACCEPT_HTML = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


def stealth_headers() -> dict[str, str]:
    """Request headers of a Safari browser opening a page."""
    return {
        "User-Agent": random_user_agent(),
        "Accept": ACCEPT_HTML,
        "Accept-Language": f"en-US,en;q=0.{random.randint(85, 95)}",
        "Accept-Encoding": "gzip, deflate, br",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }


_REFERER_SOURCES = [
    "https://www.google.com/",
    "https://www.google.com/search?q=",
    "https://www.bing.com/search?q=",
    "https://duckduckgo.com/?q=",
    None,
    None,
]


def random_referer() -> str | None:
    """A referer that looks like organic traffic, or None for a direct visit."""
    return random.choice(_REFERER_SOURCES)
