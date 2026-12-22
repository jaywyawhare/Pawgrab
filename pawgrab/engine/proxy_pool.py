from __future__ import annotations

import asyncio
import enum
import random
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import structlog

from pawgrab.config import settings
from pawgrab.utils.url_safety import mask_url_password, redact_url_creds

logger = structlog.get_logger()
_VALID_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks5", "socks5h"})
_HEALTH_CHECK_URLS = [
    "https://ifconfig.me/ip",
    "https://api.ipify.org",
    "https://icanhazip.com",
]
_RECENT_WINDOW = 300.0


def _split(urls: str) -> list[str]:
    return [u.strip() for u in urls.split(",") if u.strip()]


class RotationPolicy(enum.Enum):
    ROUND_ROBIN = "round_robin"
    RANDOM = "random"
    LEAST_USED = "least_used"


@dataclass
class ProxyEntry:
    url: str
    ok: bool = True
    tier: str = "standard"
    speed: float = 0.0
    offered: int = 0
    succeed: int = 0
    timeouts: int = 0
    failures: int = 0
    reanimated: int = 0
    recent_offered: int = 0
    recent_succeed: int = 0
    recent_timeouts: int = 0
    recent_failures: int = 0
    recent_window_start: float = field(default_factory=time.monotonic)
    reanimate_after: float | None = None

    def _reset_window_if_needed(self) -> None:
        now = time.monotonic()
        if now - self.recent_window_start >= _RECENT_WINDOW:
            self.recent_offered = 0
            self.recent_succeed = 0
            self.recent_timeouts = 0
            self.recent_failures = 0
            self.recent_window_start = now

    def mark_success(self, speed: float | None = None) -> None:
        self._reset_window_if_needed()
        self.ok = True
        self.reanimate_after = None
        self.succeed += 1
        self.recent_succeed += 1
        if speed is not None:
            self.speed = self.speed * 0.7 + speed * 0.3 if self.speed else speed

    def mark_failure(self, is_timeout: bool = False, backoff_seconds: float = 60.0) -> None:
        self._reset_window_if_needed()
        self.ok = False
        self.failures += 1
        self.recent_failures += 1
        if is_timeout:
            self.timeouts += 1
            self.recent_timeouts += 1
        self.reanimate_after = time.monotonic() + backoff_seconds

    def should_skip(self, offer_limit: int) -> bool:
        self._reset_window_if_needed()
        if self.reanimate_after is not None and time.monotonic() >= self.reanimate_after:
            self.ok = True
            self.reanimate_after = None
            self.reanimated += 1
        return not self.ok or self.recent_offered >= offer_limit

    def should_evict(self, failure_threshold: int) -> bool:
        self._reset_window_if_needed()
        return self.recent_succeed == 0 and self.recent_failures >= failure_threshold

    @property
    def is_socks(self) -> bool:
        return self.url.startswith(("socks4://", "socks5://", "socks5h://"))

    def snapshot(self) -> dict:
        self._reset_window_if_needed()
        return {
            "url": mask_url_password(self.url),
            "ok": self.ok,
            "speed": round(self.speed, 4),
            "offered": self.offered,
            "succeed": self.succeed,
            "timeouts": self.timeouts,
            "failures": self.failures,
            "reanimated": self.reanimated,
            "recent_offered": self.recent_offered,
            "recent_succeed": self.recent_succeed,
            "recent_timeouts": self.recent_timeouts,
            "recent_failures": self.recent_failures,
            "is_socks": self.is_socks,
        }


class ProxyPool:
    def __init__(self) -> None:
        self._entries: list[ProxyEntry] = []
        self._lock = asyncio.Lock()
        self._rotation_index: int = 0
        self._eviction_task: asyncio.Task | None = None
        self._health_task: asyncio.Task | None = None
        self._policy = RotationPolicy.ROUND_ROBIN

    async def start(self) -> None:
        try:
            self._policy = RotationPolicy(settings.proxy_rotation_policy)
        except ValueError:
            self._policy = RotationPolicy.ROUND_ROBIN
        for url in _split(settings.proxy_urls) or ([settings.proxy_url] if settings.proxy_url else []):
            self.add_proxy(url)
        for url in _split(settings.proxy_urls_premium):
            self.add_proxy(url, tier="premium")
        if self._entries:
            self._start_loops()
            logger.info("proxy_pool_started", count=len(self._entries), policy=self._policy.value)

    def _start_loops(self) -> None:
        if self._eviction_task is None:
            self._eviction_task = asyncio.create_task(self._eviction_loop())
        if self._health_task is None and settings.proxy_health_check:
            self._health_task = asyncio.create_task(self._health_check_loop())

    async def stop(self) -> None:
        for task in (self._eviction_task, self._health_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._eviction_task = None
        self._health_task = None
        logger.info("proxy_pool_stopped", count=len(self._entries))

    def add_proxy(self, url: str, tier: str = "standard") -> bool:
        """Add a proxy; False when its scheme is invalid or it is already there.
        @param tier str - standard (datacenter) or premium (residential, mobile)
        """
        parsed = urlparse(url)
        if parsed.scheme not in _VALID_PROXY_SCHEMES:
            logger.warning(
                "proxy_invalid_scheme",
                url=redact_url_creds(url),
                scheme=parsed.scheme,
                valid=sorted(_VALID_PROXY_SCHEMES),
            )
            return False
        if any(entry.url == url for entry in self._entries):
            return False
        self._entries.append(ProxyEntry(url=url, tier=tier))
        if len(self._entries) == 1:
            self._start_loops()
        return True

    def remove_proxy(self, url: str) -> bool:
        """Remove a proxy; False when it is not there."""
        for i, entry in enumerate(self._entries):
            if entry.url == url:
                self._entries.pop(i)
                return True
        return False

    async def get_proxy(self, premium: bool = False) -> ProxyEntry | None:
        """The next healthy proxy of a tier; the caller must mark its success or failure.
        @param premium bool - use the residential proxies, to get past anti-bot blocks
        """
        async with self._lock:
            if not self._entries:
                return None
            want_tier = "premium" if premium else "standard"
            offer_limit = settings.proxy_offer_limit
            tier = [e for e in self._entries if e.tier == want_tier]
            candidates = [e for e in tier if not e.should_skip(offer_limit)] or [e for e in tier if e.ok]
            if not candidates:
                return None
            if self._policy == RotationPolicy.RANDOM:
                entry = random.choice(candidates)
            elif self._policy == RotationPolicy.LEAST_USED:
                entry = min(candidates, key=lambda e: e.offered)
            else:
                entry = self._pick_round_robin(candidates)
                if entry is None:
                    return None
            entry.offered += 1
            entry.recent_offered += 1
            return entry

    def last_resort(self) -> ProxyEntry | None:
        """The standard proxy closest to recovery, since going direct would expose the server's address."""
        standard = [e for e in self._entries if e.tier == "standard"]
        return min(standard, key=lambda e: e.reanimate_after or 0.0, default=None)

    def _pick_round_robin(self, candidates: list[ProxyEntry]) -> ProxyEntry | None:
        n = len(self._entries)
        for _ in range(n):
            entry = self._entries[self._rotation_index % n]
            self._rotation_index += 1
            if entry in candidates:
                return entry
        return None

    def snapshot(self) -> list[dict]:
        return [e.snapshot() for e in self._entries]

    def pool_stats(self) -> dict:
        active = sum(e.ok for e in self._entries)
        speeds = [e.speed for e in self._entries if e.ok and e.speed > 0]
        return {
            "total": len(self._entries),
            "active": active,
            "evicted": len(self._entries) - active,
            "avg_speed": round(sum(speeds) / len(speeds), 4) if speeds else 0.0,
            "policy": self._policy.value,
        }

    async def _eviction_loop(self) -> None:
        """Every minute, rest the proxies that keep failing."""
        while True:
            await asyncio.sleep(60)
            threshold = settings.proxy_evict_after_failures
            backoff = settings.proxy_backoff_seconds
            for entry in self._entries:
                if entry.ok and entry.should_evict(threshold):
                    entry.ok = False
                    entry.reanimate_after = time.monotonic() + backoff
                    logger.info("proxy_evicted", url=redact_url_creds(entry.url), recent_failures=entry.recent_failures)

    async def _check_one_proxy(self, entry: ProxyEntry) -> None:
        from curl_cffi.requests import AsyncSession

        check_url = random.choice(_HEALTH_CHECK_URLS)
        health_timeout = 15 if entry.is_socks else 10
        t0 = time.monotonic()
        try:
            async with AsyncSession(proxy=entry.url, timeout=health_timeout) as session:
                resp = await session.get(check_url, timeout=health_timeout)
                if resp.status_code == 200:
                    latency = time.monotonic() - t0
                    entry.mark_success(speed=latency)
                    logger.info("proxy_health_ok", url=redact_url_creds(entry.url), latency=round(latency, 3), socks=entry.is_socks)
                else:
                    entry.mark_failure(backoff_seconds=settings.proxy_backoff_seconds)
                    logger.info("proxy_health_fail", url=redact_url_creds(entry.url), status=resp.status_code, socks=entry.is_socks)
        except Exception as exc:
            entry.mark_failure(is_timeout="timeout" in str(exc).lower(), backoff_seconds=settings.proxy_backoff_seconds)
            logger.info("proxy_health_error", url=redact_url_creds(entry.url), error=str(exc), socks=entry.is_socks)

    async def _health_check_loop(self) -> None:
        while True:
            await asyncio.sleep(settings.proxy_health_check_interval)
            entries = list(self._entries)
            if entries:
                await asyncio.gather(*[self._check_one_proxy(e) for e in entries], return_exceptions=True)
