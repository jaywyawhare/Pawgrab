from __future__ import annotations

import asyncio
import ipaddress
import time

import structlog

from pawgrab.utils.url_safety import SSRFError, resolve_public

logger = structlog.get_logger()

_HANDSHAKE_TIMEOUT_S = 10.0
_CONNECT_TIMEOUT_S = 30.0
_NEXT_ADDRESS_DELAY_S = 0.3
_HOST_TTL_S = 30.0
_MAX_HOSTS = 2000
_CHUNK = 256 * 1024

_OK, _FAILED, _NOT_ALLOWED, _HOST_UNREACHABLE, _BAD_COMMAND = 0, 1, 2, 4, 7


class EgressFilter:
    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self._clients: set[asyncio.Task] = set()
        self._hosts: dict[str, tuple[float, asyncio.Task[list[str]]]] = {}

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=_CHUNK, backlog=512)

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"socks5://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for task in self._clients:
            task.cancel()
        if self._clients:
            await asyncio.wait(self._clients, timeout=5)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._clients.add(task)
        remote = None
        try:
            async with asyncio.timeout(_HANDSHAKE_TIMEOUT_S):
                target = await _read_request(reader, writer)
            if target is None:
                _reply(writer, _BAD_COMMAND)
                return
            host, port = target
            try:
                addresses = await self._addresses(host)
            except SSRFError:
                logger.warning("browser_connection_blocked_ssrf", host=host, port=port)
                _reply(writer, _NOT_ALLOWED)
                return
            except Exception:
                _reply(writer, _HOST_UNREACHABLE)
                return
            try:
                remote_reader, remote = await _connect(addresses, port)
            except OSError:
                _reply(writer, _FAILED)
                return
            _reply(writer, _OK)
            await _relay(reader, writer, remote_reader, remote)
        except (OSError, EOFError, asyncio.CancelledError):
            pass
        finally:
            writer.close()
            if remote is not None:
                remote.close()
            self._clients.discard(task)

    async def _addresses(self, host: str) -> list[str]:
        """Checked addresses of a host, looked up once for the many connections a page opens."""
        expires, lookup = self._hosts.get(host, (0.0, None))
        if lookup is None or expires < time.monotonic():
            if len(self._hosts) >= _MAX_HOSTS:
                self._hosts.clear()
            lookup = asyncio.create_task(resolve_public(host))
            self._hosts[host] = (time.monotonic() + _HOST_TTL_S, lookup)
        try:
            return await asyncio.shield(lookup)
        except Exception:
            self._hosts.pop(host, None)
            raise


async def _read_request(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> tuple[str, int] | None:
    """SOCKS5 greeting and request; None unless it asks for a TCP connection."""
    version, methods = await reader.readexactly(2)
    await reader.readexactly(methods)
    if version != 5:
        return None
    writer.write(b"\x05\x00")
    _, command, _, kind = await reader.readexactly(4)
    if kind == 3:
        host = (await reader.readexactly((await reader.readexactly(1))[0])).decode("ascii")
    elif kind in (1, 4):
        host = str(ipaddress.ip_address(await reader.readexactly(4 if kind == 1 else 16)))
    else:
        return None
    port = int.from_bytes(await reader.readexactly(2), "big")
    return (host, port) if command == 1 else None


def _reply(writer: asyncio.StreamWriter, code: int) -> None:
    writer.write(bytes([5, code, 0, 1]) + bytes(6))


async def _connect(addresses: list[str], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to the first address that answers, starting on the next while one is slow."""
    pending: set[asyncio.Task] = set()
    error: BaseException = OSError("no address to connect to")
    winner = None
    try:
        async with asyncio.timeout(_CONNECT_TIMEOUT_S):
            for i, address in enumerate(addresses):
                pending.add(asyncio.create_task(asyncio.open_connection(address, port, limit=_CHUNK)))
                last = i == len(addresses) - 1
                while pending and winner is None:
                    done, pending = await asyncio.wait(pending, timeout=None if last else _NEXT_ADDRESS_DELAY_S, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        if task.exception() is not None:
                            error = task.exception()
                        elif winner is None:
                            winner = task.result()
                        else:
                            task.result()[1].close()
                    if not done:
                        break
                if winner is not None:
                    return winner
        raise error
    finally:
        for task in pending:
            task.add_done_callback(_close_late)
            task.cancel()


def _close_late(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is None:
        task.result()[1].close()


async def _relay(reader, writer, remote_reader, remote) -> None:
    """Copy both ways until either side is done."""
    copies = {asyncio.create_task(_copy(reader, remote)), asyncio.create_task(_copy(remote_reader, writer))}
    try:
        await asyncio.wait(copies, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in copies:
            task.cancel()
        await asyncio.gather(*copies, return_exceptions=True)


async def _copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    while data := await source.read(_CHUNK):
        sink.write(data)
        await sink.drain()
