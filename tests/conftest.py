import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from pawgrab.config import settings
from pawgrab.engine import activity, live_session
from pawgrab.main import app, create_app
from pawgrab.queue import manager
from pawgrab.utils import url_safety

_real_getaddrinfo = socket.getaddrinfo


ADMIN = {"Authorization": "Bearer admin-secret"}


def app_client(app=None):
    """A client of an app, or of a new one that reads the settings as they are now."""
    return AsyncClient(transport=ASGITransport(app=app or create_app()), base_url="http://test")


@pytest.fixture
async def client():
    async with app_client(app) as c:
        yield c


class LocalHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body=b"", status=200, kind="text/html", **headers):
        """Answer with a body, its headers and any others."""
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        for name, value in {"Content-Type": kind, "Content-Length": len(data), **headers}.items():
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def serve(monkeypatch):
    """Start local servers that the code under test may reach."""
    monkeypatch.setattr(settings, "allow_private_urls", True)
    servers = []

    def start(handler, host="127.0.0.1"):
        server = ThreadingHTTPServer((host, 0), handler)
        server.seen, server.base = [], f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def http_session(**reply):
    """An HTTP session whose every GET gets one reply."""
    session = MagicMock(get=AsyncMock(return_value=MagicMock(status_code=200, **reply)))
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


@pytest.fixture(autouse=True)
def _empty_activity_log():
    activity._local.clear()


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """No DNS, Redis server or browser launch; public names resolve to a public address."""

    def _getaddrinfo(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name in (None, "", "localhost") or name.replace(".", "").isdigit() or ":" in name:
            return _real_getaddrinfo(host, *args, **kwargs)
        port = args[0] if args and isinstance(args[0], int) else 0
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]

    def _no_browser():
        raise RuntimeError("browser launches are disabled in unit tests")

    monkeypatch.setattr(url_safety.socket, "getaddrinfo", _getaddrinfo)
    monkeypatch.setattr("pawgrab.engine.browser.async_playwright", _no_browser)
    monkeypatch.setattr("pawgrab.engine.webhook.asyncio", SimpleNamespace(sleep=AsyncMock()))
    monkeypatch.setattr(manager.settings, "redis_url", "redis://127.0.0.1:1/0")
    monkeypatch.setattr(manager, "_redis", None)


class _FakePipeline:
    def __init__(self, redis):
        self._redis, self._calls = redis, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    def __getattr__(self, name):
        return lambda *args, **kwargs: self._calls.append((name, args, kwargs))

    async def execute(self):
        self._redis.round_trips += 1
        return [await getattr(self._redis, name)(*args, **kwargs) for name, args, kwargs in self._calls]


class FakeRedis:
    def __init__(self, data=None):
        self.data = data or {}
        self.published = []
        self.round_trips = 0

    async def hset(self, key, field=None, value=None, mapping=None):
        items = dict(mapping or {})
        if field is not None:
            items[field] = value
        self.data.setdefault(key, {}).update({k: str(v) for k, v in items.items()})

    async def hget(self, key, field):
        return self.data.get(key, {}).get(field)

    async def hgetall(self, key):
        return dict(self.data.get(key, {}))

    async def get(self, key):
        return self.data.get(key)

    async def hmget(self, key, *fields):
        return [self.data.get(key, {}).get(field) for field in fields]

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def delete(self, *keys):
        return sum(self.data.pop(k, None) is not None for k in keys)

    async def exists(self, key):
        return int(key in self.data)

    async def expire(self, key, ttl):
        return key in self.data

    async def rpush(self, key, value):
        self.data.setdefault(key, []).append(value)

    async def lpush(self, key, value):
        self.data.setdefault(key, []).insert(0, value)

    async def ltrim(self, key, start, stop):
        items = self.data.get(key, [])
        self.data[key] = items[start:] if stop == -1 else items[start : stop + 1]

    async def lrange(self, key, start, stop):
        items = self.data.get(key, [])
        return items[start:] if stop == -1 else items[start : stop + 1]

    async def llen(self, key):
        return len(self.data.get(key, []))

    async def ttl(self, key):
        return 3600 if key in self.data else -2

    async def sadd(self, key, *members):
        self.data.setdefault(key, set()).update(members)

    async def srem(self, key, *members):
        self.data.setdefault(key, set()).difference_update(members)

    async def smembers(self, key):
        return set(self.data.get(key, ()))

    async def scard(self, key):
        return len(self.data.get(key, ()))

    async def srandmember(self, key, count):
        return list(self.data.get(key, ()))[:count]

    async def zrem(self, key, *members):
        return sum(self.data.get(key, {}).pop(member, None) is not None for member in members)

    hdel = zrem

    async def zrange(self, key, start, stop, desc=False):
        items = sorted(self.data.get(key, {}), key=self.data.get(key, {}).get, reverse=desc)
        return items[start : len(items) + stop + 1 if stop < 0 else stop + 1]

    async def zrevrange(self, key, start, stop):
        return await self.zrange(key, start, stop, desc=True)

    async def zrangebyscore(self, key, low, high, start, num, withscores=False):
        items = sorted((v, k) for k, v in self.data.get(key, {}).items() if low <= v <= high)[start : start + num]
        return [(k, v) if withscores else k for v, k in items]

    async def zadd(self, key, mapping, xx=False):
        known = self.data.setdefault(key, {})
        known.update({k: v for k, v in mapping.items() if not xx or k in known})

    async def zremrangebyscore(self, key, low, high):
        kept = {k: v for k, v in self.data.get(key, {}).items() if not low <= v <= high}
        self.data[key] = kept

    async def hincrby(self, key, field, amount):
        total = int(self.data.get(key, {}).get(field, 0)) + amount
        await self.hset(key, field, total)
        return total

    async def hincrbyfloat(self, key, field, amount):
        fields = self.data.setdefault(key, {})
        fields[field] = str(float(fields.get(field, 0)) + amount)

    def pipeline(self, transaction=True):
        return _FakePipeline(self)

    async def zcard(self, key):
        return len(self.data.get(key, {}))

    async def publish(self, channel, message):
        self.published.append(message)


@pytest.fixture
def fake_redis(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(manager, "get_redis", AsyncMock(return_value=redis))
    return redis


@pytest.fixture
async def api(monkeypatch, fake_redis):
    """A client of a server whose admin key is in ADMIN."""
    monkeypatch.setattr(settings, "api_key", "admin-secret")
    monkeypatch.setattr(activity, "_local", type(activity._local)(maxlen=100))
    async with app_client() as c:
        yield c


@pytest.fixture
def live_sessions(monkeypatch):
    """The browser sessions of this process, none at first, on sites whose robots.txt allows everything."""
    monkeypatch.setattr("pawgrab.engine.robots.is_allowed", AsyncMock(return_value=True))
    live_session._LIVE.clear()
    yield
    live_session._LIVE.clear()


@pytest.fixture
def mock_redis(monkeypatch):
    """A Redis whose commands return whatever the test sets on them."""
    pipeline = AsyncMock()
    pipeline.__aenter__.return_value = pipeline
    redis = AsyncMock(pipeline=MagicMock(return_value=pipeline))
    monkeypatch.setattr(manager, "get_redis", AsyncMock(return_value=redis))
    return redis
