"""Async client for the service socket, including a gap-free reconnecting log follower."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.server import MAX_LINE_BYTES
from agent_orchestrator.models import AttemptStatus, LogLine


class ProtocolMismatch(Exception):
    """The service speaks another protocol version (or did not say hello)."""


class ConnectionLost(ConnectionError):
    """The connection to the service closed."""


_CLOSED = object()


class ApiClient:
    def __init__(self, socket_path: str | Path) -> None:
        self.socket_path = str(socket_path)
        self.service_version: str | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._events: asyncio.Queue[Any] = asyncio.Queue()
        self._next_id = 1
        self._closed = False  # set once the read loop ended: the peer is gone

    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.open_unix_connection(
            self.socket_path, limit=MAX_LINE_BYTES
        )
        try:
            hello = await self._read_hello()
        except BaseException:
            await self.close()
            raise
        self.service_version = hello.data.get("service_version")
        self._read_task = asyncio.create_task(self._read_loop())

    async def _read_hello(self) -> p.Event:
        assert self._reader is not None
        line = await self._reader.readline()
        try:
            msg = p.decode(line) if line else None
        except p.ProtocolError as exc:
            raise ProtocolMismatch(f"service did not send a valid hello: {exc}") from exc
        if not isinstance(msg, p.Event) or msg.event != p.HELLO:
            raise ProtocolMismatch("service did not send hello")
        if msg.data.get("protocol") != p.PROTOCOL_VERSION:
            raise ProtocolMismatch(
                f"protocol version mismatch: service {msg.data.get('protocol')}, client {p.PROTOCOL_VERSION}"
            )
        return msg

    async def close(self) -> None:
        if self._read_task is not None:
            self._read_task.cancel()
            await asyncio.gather(self._read_task, return_exceptions=True)
            self._read_task = None
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()
            self._writer = None
        self._fail_pending()
        self._events.put_nowait(_CLOSED)

    async def __aenter__(self) -> ApiClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def _fail_pending(self) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionLost("connection to the service closed"))
        self._pending.clear()

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                line = await self._reader.readline()
                if not line:
                    break
                try:
                    msg = p.decode(line)
                except p.ProtocolError:
                    continue
                if isinstance(msg, p.Event):
                    self._events.put_nowait(msg)
                elif isinstance(msg, p.Response) and msg.id is not None:
                    fut = self._pending.pop(msg.id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
        except (ConnectionError, ValueError, asyncio.IncompleteReadError):
            pass
        finally:
            self._closed = True
            self._fail_pending()
            self._events.put_nowait(_CLOSED)

    async def call(self, method: str, **params: Any) -> Any:
        if self._writer is None or self._writer.is_closing() or self._closed:
            raise ConnectionLost("not connected")
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            self._writer.write(p.encode(p.Request(id=req_id, method=method, params=params)))
            await self._writer.drain()
        except ConnectionError as exc:
            self._pending.pop(req_id, None)
            raise ConnectionLost(str(exc)) from exc
        resp: p.Response = await fut
        if resp.error is not None:
            raise p.ApiError(resp.error.code, resp.error.message)
        return resp.result

    async def events(self) -> AsyncIterator[p.Event]:
        """Events received on this connection; ends when it closes."""
        while True:
            item = await self._events.get()
            if item is _CLOSED:
                self._events.put_nowait(_CLOSED)
                return
            yield item


async def follow_log(
    socket_path: str | Path,
    attempt_id: int,
    from_seq: int = 0,
    *,
    reconnect_delay: float = 0.5,
    max_reconnects: int = 60,
    page_size: int = 500,
    stop_when_finished: bool = True,
) -> AsyncIterator[LogLine]:
    """Yield the attempt's log lines from `from_seq` on, strictly increasing and gap-free.

    Subscribes before reading history so nothing falls between the two, drops live events
    already covered by history, and after a disconnect reconnects and resumes from the last
    seq it delivered. Ends once the attempt finishes and its log is drained.
    """
    next_seq = from_seq
    failures = 0

    status = AttemptStatus.running

    async def history(client: ApiClient) -> AsyncIterator[LogLine]:
        nonlocal next_seq, status
        while True:
            page = await client.call(p.LOG_READ, attempt_id=attempt_id, from_seq=next_seq, limit=page_size)
            status = AttemptStatus(page["attempt_status"])
            if not page["lines"]:
                return
            for raw in page["lines"]:
                line = LogLine.model_validate(raw)
                if line.seq >= next_seq:
                    next_seq = line.seq + 1
                    yield line

    while True:
        client = ApiClient(socket_path)
        try:
            await client.connect()
            failures = 0
            await client.call(p.SUBSCRIBE, events=[p.LOG, p.ATTEMPT_CHANGED])
            async for line in history(client):
                yield line
            if stop_when_finished and status != AttemptStatus.running:
                return  # attempt is over and its log is drained (also covers finishing while disconnected)
            finished = False
            async for ev in client.events():
                if ev.event == p.LOG and ev.data.get("attempt_id") == attempt_id:
                    line = LogLine.model_validate(ev.data)
                    if line.seq >= next_seq:
                        next_seq = line.seq + 1
                        yield line
                elif (
                    stop_when_finished
                    and ev.event == p.ATTEMPT_CHANGED
                    and ev.data.get("id") == attempt_id
                    and ev.data.get("status") != AttemptStatus.running.value
                ):
                    finished = True
                    break
            if finished:
                async for line in history(client):  # anything the live stream did not carry
                    yield line
                return
        except (ConnectionError, FileNotFoundError):
            pass
        finally:
            await client.close()
        failures += 1
        if failures > max_reconnects:
            raise ConnectionLost("could not reconnect to the service")
        await asyncio.sleep(reconnect_delay)
