from __future__ import annotations

import heapq
import re
from abc import ABC, abstractmethod
from collections import deque
from urllib.parse import urlparse


class URLScorer:
    _HIGH_VALUE_PATTERNS = re.compile(
        r"/(article|blog|post|news|docs|guide|tutorial|product|page|category)",
        re.IGNORECASE,
    )
    _LOW_VALUE_PATTERNS = re.compile(
        r"/(tag|author|comment|feed|rss|print|share|login|register|cart|checkout)",
        re.IGNORECASE,
    )

    def __init__(self, keywords: list[str] | None = None):
        self.keywords = [k.lower() for k in (keywords or [])]

    def score(self, url: str) -> float:
        """Priority of a URL, from 0.0 to 1.0."""
        parsed = urlparse(url)
        path = parsed.path.lower()
        score = 0.5
        depth = path.count("/")
        if depth <= 2:
            score += 0.15
        elif depth >= 5:
            score -= 0.15
        url_lower = url.lower()
        if any(keyword in url_lower for keyword in self.keywords):
            score += 0.2
        if self._HIGH_VALUE_PATTERNS.search(path):
            score += 0.1
        if self._LOW_VALUE_PATTERNS.search(path):
            score -= 0.2
        query_params = parsed.query.count("&") + (1 if parsed.query else 0)
        if query_params > 3:
            score -= 0.1
        return max(0.0, min(1.0, score))


class CrawlStrategy(ABC):
    @abstractmethod
    def add(self, url: str, depth: int) -> None:
        """Add a URL to the frontier."""

    @abstractmethod
    def next(self) -> tuple[str, int] | None:
        """The next (url, depth) to visit, or None when there is none."""

    @abstractmethod
    def __len__(self) -> int: ...

    @property
    def is_empty(self) -> bool:
        return len(self) == 0


class _QueueStrategy(CrawlStrategy):
    def __init__(self):
        self._queue: deque[tuple[str, int]] = deque()

    def add(self, url: str, depth: int) -> None:
        self._queue.append((url, depth))

    def __len__(self) -> int:
        return len(self._queue)

    def to_list(self) -> list[tuple[str, int]]:
        return list(self._queue)


class BFSStrategy(_QueueStrategy):
    def next(self) -> tuple[str, int] | None:
        return self._queue.popleft() if self._queue else None


class DFSStrategy(_QueueStrategy):
    def next(self) -> tuple[str, int] | None:
        return self._queue.pop() if self._queue else None


class BestFirstStrategy(CrawlStrategy):
    def __init__(self, scorer: URLScorer | None = None):
        self.scorer = scorer or URLScorer()
        self._heap: list[tuple[float, int, str, int]] = []
        self._counter = 0

    def add(self, url: str, depth: int) -> None:
        score = self.scorer.score(url)
        self._counter += 1
        heapq.heappush(self._heap, (-score, self._counter, url, depth))

    def next(self) -> tuple[str, int] | None:
        if self._heap:
            _, _, url, depth = heapq.heappop(self._heap)
            return (url, depth)
        return None

    def __len__(self) -> int:
        return len(self._heap)

    def to_list(self) -> list[tuple[str, int]]:
        return [(url, depth) for _, _, url, depth in self._heap]


def get_strategy(
    name: str,
    *,
    keywords: list[str] | None = None,
) -> CrawlStrategy:
    """Create a crawl strategy: bfs, dfs or best_first."""
    match name:
        case "bfs":
            return BFSStrategy()
        case "dfs":
            return DFSStrategy()
        case "best_first":
            return BestFirstStrategy(scorer=URLScorer(keywords=keywords))
        case _:
            raise ValueError(f"Unknown crawl strategy: {name}")
