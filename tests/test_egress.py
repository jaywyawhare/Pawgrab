import asyncio
import socket

import pytest

from pawgrab.engine import egress
from pawgrab.engine.egress import EgressFilter
from pawgrab.utils import url_safety
from pawgrab.utils.url_safety import SSRFError, resolve_public


@pytest.fixture
async def filter_():
    f = EgressFilter()
    await f.start()
    yield f
    await f.stop()


@pytest.fixture
async def echo(monkeypatch):
    """A server on 127.0.0.1, which counts as public here; every other address keeps its class."""

    async def _echo(reader, writer):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        writer.close()

    blocked = url_safety._ip_blocked
    monkeypatch.setattr(url_safety, "_ip_blocked", lambda a: str(a) != "127.0.0.1" and blocked(a))
    server = await asyncio.start_server(_echo, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()


def _names(monkeypatch, **hosts):
    looked_up = []

    async def _resolve(host):
        looked_up.append(host)
        answer = hosts.get(host.replace(".test", ""), OSError("no such host"))
        if isinstance(answer, Exception):
            raise answer
        return answer.pop(0) if isinstance(answer[0], list) else answer

    monkeypatch.setattr(url_safety, "_resolve", _resolve)
    return looked_up


async def _dial(filter_, host, port, command=1):
    reader, writer = await asyncio.open_connection("127.0.0.1", int(filter_.url.rsplit(":", 1)[1]))
    writer.write(b"\x05\x01\x00")
    assert await reader.readexactly(2) == b"\x05\x00"
    try:
        address = b"\x01" + socket.inet_aton(host) if host[0].isdigit() else b"\x04" + socket.inet_pton(socket.AF_INET6, host)
    except OSError:
        address = b"\x03" + bytes([len(host)]) + host.encode()
    writer.write(bytes([5, command, 0]) + address + port.to_bytes(2, "big"))
    code = (await reader.readexactly(10))[1]
    return code, reader, writer


async def test_relays_to_a_public_name(filter_, echo, monkeypatch):
    _names(monkeypatch, site=["127.0.0.1"])
    code, reader, writer = await _dial(filter_, "site.test", echo)
    assert code == 0
    payload = b"x" * 3_000_000
    writer.write(payload)
    assert await reader.readexactly(len(payload)) == payload
    writer.close()


@pytest.mark.parametrize("host", ["169.254.169.254", "10.0.0.5", "::1", "metadata.google.internal", "db.local", "inside.test", "mixed.test"])
async def test_refuses_private_targets(filter_, monkeypatch, host):
    _names(monkeypatch, inside=["10.0.0.5"], mixed=["93.184.216.34", "10.0.0.5"], **{host: [host]})
    code, reader, _ = await _dial(filter_, host, 80)
    assert code == 2
    assert await reader.read() == b""


async def test_dials_the_address_it_checked(filter_, echo, monkeypatch):
    """A second lookup is what DNS rebinding needs."""
    looked_up = _names(monkeypatch, rebind=[["127.0.0.1"], ["10.0.0.5"]])
    codes = [(await _dial(filter_, "rebind.test", echo))[0] for _ in range(3)]
    assert codes == [0, 0, 0] and looked_up == ["rebind.test"]
    monkeypatch.setattr(egress, "_HOST_TTL_S", 0)
    filter_._hosts.clear()
    assert (await _dial(filter_, "rebind.test", echo))[0] == 2


async def test_reports_dead_names_ports_and_commands(filter_, echo, monkeypatch):
    _names(monkeypatch, site=["127.0.0.1"])
    assert (await _dial(filter_, "gone.test", 80))[0] == 4
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        assert (await _dial(filter_, "site.test", free.getsockname()[1]))[0] == 1
    assert (await _dial(filter_, "site.test", echo, command=3))[0] == 7


async def test_lost_dns_packet_is_retried(filter_, echo, monkeypatch):
    answers = [TimeoutError(), ["127.0.0.1"]]

    async def _resolve(host):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(url_safety, "_resolve", _resolve)
    assert (await _dial(filter_, "site.test", echo))[0] == 0


async def test_tries_the_next_address(filter_, echo, monkeypatch):
    monkeypatch.setattr(url_safety, "_ip_blocked", lambda a: False)
    _names(monkeypatch, dual=["::1", "127.0.0.1"])
    assert (await _dial(filter_, "dual.test", echo))[0] == 0


async def test_slow_address_does_not_hold_up_the_next(echo, monkeypatch):
    real, closed = asyncio.open_connection, []

    async def _open(address, port, **kw):
        if address == "slow":
            try:
                await asyncio.sleep(60)
            finally:
                closed.append(address)
        return await real(address, port, **kw)

    monkeypatch.setattr(egress.asyncio, "open_connection", _open)
    monkeypatch.setattr(egress, "_NEXT_ADDRESS_DELAY_S", 0.01)
    async with asyncio.timeout(2):
        _, writer = await egress._connect(["slow", "127.0.0.1"], echo)
    writer.close()
    await asyncio.sleep(0)
    assert closed == ["slow"]


async def test_stop_drops_open_connections(echo, monkeypatch):
    _names(monkeypatch, site=["127.0.0.1"])
    f = EgressFilter()
    await f.start()
    _, reader, _ = await _dial(f, "site.test", echo)
    await f.stop()
    assert await reader.read() == b""
    assert not f._clients


async def test_resolve_public_follows_the_settings(monkeypatch):
    _names(monkeypatch, inside=["10.0.0.5"])
    with pytest.raises(SSRFError):
        await resolve_public("inside.test")
    monkeypatch.setattr(url_safety.settings, "allow_private_urls", True)
    assert await resolve_public("inside.test") == ["10.0.0.5"]
