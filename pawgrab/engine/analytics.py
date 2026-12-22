from __future__ import annotations

import re
import time
from collections import defaultdict
from threading import Lock

_ID_SEGMENT_RE = re.compile(r"/(?:[0-9a-f]{8,}(?:-[0-9a-f]+)*|\d+)(?=[/.]|$)", re.IGNORECASE)


class UsageTracker:
    _MAX_CLIENTS = 10_000
    _MAX_ENDPOINTS = 200

    def __init__(self):
        self._lock = Lock()
        self._requests: dict[str, int] = defaultdict(int)
        self._bandwidth: dict[str, int] = defaultdict(int)
        self._endpoints: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._errors: dict[str, int] = defaultdict(int)
        self._last_seen: dict[str, float] = {}
        self._first_seen: dict[str, float] = {}

    def _evict_if_needed(self, incoming: str) -> None:
        """Make room for a new client by dropping the one seen least recently."""
        if incoming in self._requests or len(self._requests) < self._MAX_CLIENTS:
            return
        oldest = min(self._last_seen, key=self._last_seen.get, default=None)
        if oldest is None:
            return
        for d in (self._requests, self._bandwidth, self._endpoints, self._errors, self._last_seen, self._first_seen):
            d.pop(oldest, None)

    def record_request(self, client_key: str, endpoint: str, response_size: int = 0, is_error: bool = False):
        now = time.time()
        with self._lock:
            self._evict_if_needed(client_key)
            self._requests[client_key] += 1
            self._bandwidth[client_key] += response_size
            endpoints = self._endpoints[client_key]
            endpoint = _ID_SEGMENT_RE.sub("/{id}", endpoint)
            endpoints[endpoint if endpoint in endpoints or len(endpoints) < self._MAX_ENDPOINTS else "other"] += 1
            self._last_seen[client_key] = now
            self._first_seen.setdefault(client_key, now)
            if is_error:
                self._errors[client_key] += 1

    def get_usage(self, client_key: str) -> dict:
        """Usage of one client."""
        with self._lock:
            if client_key not in self._requests:
                return {"client": client_key, "total_requests": 0}
            return {
                "client": client_key,
                "total_requests": self._requests[client_key],
                "total_bandwidth_bytes": self._bandwidth[client_key],
                "total_errors": self._errors.get(client_key, 0),
                "endpoints": dict(self._endpoints.get(client_key, {})),
                "first_seen": self._first_seen.get(client_key, 0),
                "last_seen": self._last_seen.get(client_key, 0),
                "error_rate": round(self._errors.get(client_key, 0) / max(self._requests[client_key], 1), 4),
            }

    def get_summary(self) -> dict:
        """Usage of all clients together."""
        with self._lock:
            total_requests = sum(self._requests.values())
            total_bandwidth = sum(self._bandwidth.values())
            total_errors = sum(self._errors.values())
            unique_clients = len(self._requests)
            top_clients = sorted(self._requests.items(), key=lambda x: x[1], reverse=True)[:10]
            endpoint_totals: dict[str, int] = defaultdict(int)
            for client_endpoints in self._endpoints.values():
                for ep, count in client_endpoints.items():
                    endpoint_totals[ep] += count
        return {
            "total_requests": total_requests,
            "total_bandwidth_bytes": total_bandwidth,
            "total_errors": total_errors,
            "unique_clients": unique_clients,
            "error_rate": round(total_errors / max(total_requests, 1), 4),
            "top_clients": [{"client": k, "requests": v} for k, v in top_clients],
            "endpoints": dict(sorted(endpoint_totals.items(), key=lambda x: x[1], reverse=True)),
        }


usage_tracker = UsageTracker()
