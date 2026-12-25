from __future__ import annotations

import asyncio
from threading import Lock

import structlog

from pawgrab.queue import manager

logger = structlog.get_logger()
_REDIS_KEY = "pawgrab:metrics"
_SYNC_INTERVAL_S = 5.0


class _Counter:
    __slots__ = ("_value", "_lock")

    def __init__(self):
        self._value = 0
        self._lock = Lock()

    def inc(self, n: int = 1):
        with self._lock:
            self._value += n

    @property
    def value(self) -> int:
        return self._value


class _Histogram:
    __slots__ = ("_sum", "_count", "_buckets", "_bucket_bounds", "_lock")

    def __init__(self, buckets: tuple[float, ...] = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)):
        self._sum = 0.0
        self._count = 0
        self._bucket_bounds = buckets
        self._buckets = [0] * len(buckets)
        self._lock = Lock()

    def observe(self, value: float):
        with self._lock:
            self._sum += value
            self._count += 1
            for i, bound in enumerate(self._bucket_bounds):
                if value <= bound:
                    self._buckets[i] += 1
                    break

    @property
    def count(self) -> int:
        return self._count

    @property
    def sum(self) -> float:
        return self._sum

    def values(self) -> dict[str, float]:
        with self._lock:
            buckets = {f"le:{bound}": n for bound, n in zip(self._bucket_bounds, self._buckets, strict=True)}
            return {"count": self._count, "sum": self._sum, **buckets}

    def snapshot(self, values: dict[str, float] | None = None) -> dict:
        """Export the histogram with cumulative buckets.

        @param values dict - totals to export instead of this process's own
        """
        values = values or self.values()
        cumulative = 0
        buckets = {}
        for bound in self._bucket_bounds:
            cumulative += values[f"le:{bound}"]
            buckets[str(bound)] = cumulative
        buckets["+Inf"] = values["count"]
        return {"count": values["count"], "sum": round(values["sum"], 4), "buckets": buckets}


_COUNTERS = {
    "scrape_total": "Total scrape requests",
    "scrape_success": "Successful scrape requests",
    "scrape_failed": "Failed scrape requests",
    "scrape_cached": "Cache-hit scrape requests",
    "extract_total": "Pages sent to structured extraction",
    "extract_success": "Pages extracted successfully",
    "extract_failed": "Pages whose extraction failed",
    "crawl_total": "Total crawl jobs",
    "crawl_pages": "Total pages crawled",
    "batch_total": "Total batch jobs",
    "search_total": "Total search requests",
    "fetch_tier_curl": "Fetches served by the curl_cffi tier",
    "fetch_tier_browser": "Fetches escalated to the stealth browser tier",
    "fetch_tier_proxy": "Fetches escalated to the proxy browser tier",
    "agent_total": "Total agent runs",
    "answer_total": "Total answered questions",
    "index_hits": "Content-index cache hits served instead of a live fetch",
}
_HISTOGRAMS = {
    "request_duration": "HTTP request duration",
    "scrape_duration": "Scrape pipeline duration",
}


class Metrics:
    def __init__(self):
        for name in _COUNTERS:
            setattr(self, name, _Counter())
        for name in _HISTOGRAMS:
            setattr(self, name, _Histogram())
        self._sent: dict[str, float] = {}
        self._shared: dict[str, float] = {}
        self._task: asyncio.Task | None = None

    def _local(self) -> dict[str, float]:
        values = {name: getattr(self, name).value for name in _COUNTERS}
        for name in _HISTOGRAMS:
            values.update({f"{name}:{field}": value for field, value in getattr(self, name).values().items()})
        return values

    def _totals(self) -> dict[str, float]:
        """The last totals read from Redis plus what this process has not sent yet."""
        return {name: value - self._sent.get(name, 0) + self._shared.get(name, 0) for name, value in self._local().items()}

    async def sync(self) -> None:
        """Add this process's new counts to the totals in Redis and read the totals back."""
        local = self._local()
        redis = await manager.get_redis()
        async with redis.pipeline(transaction=True) as pipe:
            for name, value in local.items():
                added = value - self._sent.get(name, 0)
                if added:
                    pipe.hincrbyfloat(_REDIS_KEY, name, added)
            pipe.hgetall(_REDIS_KEY)
            shared = (await pipe.execute())[-1]
        self._sent = local
        self._shared = {name: float(value) if name.endswith(":sum") else int(float(value)) for name, value in shared.items()}

    async def sync_forever(self) -> None:
        """Sync with Redis at an interval until cancelled."""
        while True:
            try:
                await self.sync()
            except Exception as exc:
                logger.debug("metrics_sync_failed", error=str(exc))
            await asyncio.sleep(_SYNC_INTERVAL_S)

    def start(self) -> None:
        self._task = asyncio.create_task(self.sync_forever())

    async def stop(self) -> None:
        """End the background sync and send what is left."""
        if self._task:
            self._task.cancel()
            await asyncio.wait({self._task})
            self._task = None
        try:
            await self.sync()
        except Exception as exc:
            logger.debug("metrics_sync_failed", error=str(exc))

    def _histogram(self, name: str, totals: dict[str, float]) -> dict:
        prefix = f"{name}:"
        return getattr(self, name).snapshot({k.removeprefix(prefix): v for k, v in totals.items() if k.startswith(prefix)})

    def to_prometheus(self) -> str:
        """Export metrics in Prometheus text exposition format."""
        totals = self._totals()
        lines = []
        for name, help_text in _COUNTERS.items():
            lines += [f"# HELP pawgrab_{name} {help_text}", f"# TYPE pawgrab_{name} counter", f"pawgrab_{name} {totals[name]}"]
        for name, help_text in _HISTOGRAMS.items():
            metric, snap = f"pawgrab_{name}_seconds", self._histogram(name, totals)
            lines += [f"# HELP {metric} {help_text}", f"# TYPE {metric} histogram"]
            lines += [f'{metric}_bucket{{le="{bound}"}} {count}' for bound, count in snap["buckets"].items()]
            lines += [f"{metric}_sum {snap['sum']}", f"{metric}_count {snap['count']}"]
        return "\n".join(lines) + "\n"

    def to_dict(self) -> dict:
        """Export metrics as a JSON-friendly dict."""
        totals = self._totals()

        def group(prefix: str, *names: str) -> dict:
            return {name: totals[f"{prefix}_{name}"] for name in names}

        return {
            "scrape": group("scrape", "total", "success", "failed", "cached"),
            "extract": group("extract", "total", "success", "failed"),
            "crawl": group("crawl", "total", "pages"),
            "batch": group("batch", "total"),
            "search": group("search", "total"),
            "fetch_tiers": group("fetch_tier", "curl", "browser", "proxy"),
            "agent": group("agent", "total"),
            "index": group("index", "hits"),
            **{name: self._histogram(name, totals) for name in _HISTOGRAMS},
        }


metrics = Metrics()
