"""The app's connection to the service, plain asyncio: connect, start the service, reconnect, stop it.

Knows nothing about Qt. `on_state` and `on_event` are called from the event loop that runs `run()`.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import ApiClient, ConnectionLost, ProtocolMismatch, follow_log
from agent_orchestrator.launcher import LaunchError, ensure_running
from agent_orchestrator.models import AttemptEvent, LogLine
from agent_orchestrator.paths import Paths

MAX_RESTARTS = 3
RESTART_WINDOW_S = 300.0
CONNECT_TIMEOUT_S = 10.0
CALL_TIMEOUT_S = 60.0
GONE_TIMEOUT_S = 40.0  # a stopping service may first wait for its running step
LOG_BATCH = 500
LOG_FLUSH_S = 0.06


class Link(StrEnum):
    connecting = "connecting"
    online = "online"
    offline = "offline"  # retrying by itself
    failed = "failed"  # gave up starting the service; still notices one started by someone else
    mismatch = "mismatch"
    stopped = "stopped"  # the user stopped it here: never restarted on our own


@dataclass(frozen=True)
class LinkState:
    link: Link
    text: str = ""
    log_tail: str = ""
    detail: str = ""  # the raw system error, for the service screen
    service_version: str | None = None


Launch = Callable[[Paths], Awaitable[Path]]


async def _hello(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    try:
        msg = p.decode(await reader.readline())
    except (p.ProtocolError, ValueError):
        return None
    return msg.data if isinstance(msg, p.Event) and msg.event == p.HELLO else None


async def probe(path: Path) -> dict[str, Any] | None:
    """The hello of whatever listens on `path`; None if it says nothing sensible."""
    reader, writer = await asyncio.open_unix_connection(str(path))
    try:
        return await _hello(reader)
    finally:
        writer.transport.abort()


async def raw_stop(path: Path, force: bool) -> None:
    """`service.stop` for a service of another protocol version, which ApiClient refuses to talk to."""
    reader, writer = await asyncio.open_unix_connection(str(path), limit=p.MAX_REPLY_BYTES)
    try:
        await _hello(reader)
        writer.write(p.encode(p.Request(id=1, method=p.SERVICE_STOP, params={"force": force})))
        await writer.drain()
        while line := await reader.readline():
            try:
                msg = p.decode(line)
            except p.ProtocolError:
                continue
            if isinstance(msg, p.Response):
                if msg.error is not None:
                    raise p.ApiError(msg.error.code, msg.error.message)
                return
    except ConnectionError:
        pass  # it went down before the reply left
    finally:
        writer.transport.abort()


class Session:
    def __init__(
        self,
        paths: Paths,
        *,
        socket: Path | None = None,
        launch: Launch = ensure_running,
        on_state: Callable[[LinkState], None] = lambda state: None,
        on_event: Callable[[p.Event], None] = lambda event: None,
        clock: Callable[[], float] = time.monotonic,
        retry_s: float = 1.0,
    ) -> None:
        """`socket`: connect only there and never start a service (AO_SOCKET)."""
        self.paths = paths
        self.autostart = socket is None
        self.path = socket or paths.socket
        self.state = LinkState(Link.connecting)
        self._launch = launch
        self._on_state = on_state
        self._on_event = on_event
        self._clock = clock
        self._retry_s = retry_s
        self._client: ApiClient | None = None
        self._restarts: deque[float] = deque()
        self._fresh = True  # the first start of the service is not a restart
        self._gave_up = False
        self._stopped = False
        self._restarting = False
        self._wake = asyncio.Event()

    # ---- the loop ----

    async def run(self) -> None:
        try:
            while True:
                client = await self._connect()
                self._fresh = self._gave_up = False
                self._client = client
                self._set(LinkState(Link.online, service_version=client.service_version))
                async for event in client.events():
                    self._on_event(event)
                self._client = None
                await client.close()
                if not self._stopped:
                    self._set(LinkState(Link.offline, "Связь со службой потеряна, переподключаюсь…"))
        finally:
            if self._client is not None:
                await self._client.close()
                self._client = None

    def _set(self, state: LinkState) -> None:
        if state != self.state:
            self.state = state
            self._on_state(state)

    async def _pause(self, seconds: float | None) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), seconds)
        self._wake.clear()

    async def _open(self) -> ApiClient:
        client = ApiClient(self.path)
        async with asyncio.timeout(CONNECT_TIMEOUT_S):
            await client.connect()
            try:
                await client.call(p.SUBSCRIBE, events=[p.TASK_CHANGED, p.ATTEMPT_CHANGED])
            except BaseException:
                await client.close()
                raise
        return client

    async def _connect(self) -> ApiClient:
        while True:
            detail = ""
            if self._stopped:
                self._set(LinkState(Link.stopped, "Служба остановлена. Агенты не работают."))
                await self._pause(None)
                continue
            if self._restarting:
                await self._relaunch()
                continue
            try:
                return await self._open()
            except ProtocolMismatch:
                if (hello := await self._probe()) is not None:
                    self._set(LinkState(
                        Link.mismatch, f"Служба говорит на протоколе {hello.get('protocol')}, "
                        f"приложение на {p.PROTOCOL_VERSION}.", service_version=str(hello.get("service_version"))))
                    await self._pause(self._retry_s * 3)
                    continue
                reason = "служба закрыла соединение"  # it was going down: like any lost connection
            except TimeoutError:
                reason = "служба не отвечает"
            except p.ApiError as exc:
                reason = exc.message
            except OSError as exc:
                detail = str(exc)
                reason = ("она не запущена" if isinstance(exc, FileNotFoundError)
                          else "она не отвечает" if isinstance(exc, ConnectionRefusedError)
                          else "нет прав на сокет" if isinstance(exc, PermissionError) else "ошибка соединения")
            if self._gave_up or not self.autostart:
                if not self._gave_up:
                    self._set(LinkState(Link.offline, f"Нет связи со службой ({reason}), переподключаюсь…", detail=detail))
                await self._pause(self._retry_s)
            elif not self._may_launch():
                self._gave_up = True
                self._set(LinkState(Link.failed, "Служба падает: три перезапуска за пять минут не помогли."))
            else:
                self._set(LinkState(Link.connecting, "Запускаю службу…"))
                await self._start_service()

    async def _probe(self) -> dict[str, Any] | None:
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_S):
                hello = await probe(self.path)
        except (OSError, TimeoutError):
            return None
        return hello if hello is not None and hello.get("protocol") != p.PROTOCOL_VERSION else None

    def _may_launch(self) -> bool:
        if self._fresh:
            self._fresh = False
            return True
        now = self._clock()
        while self._restarts and now - self._restarts[0] >= RESTART_WINDOW_S:
            self._restarts.popleft()
        if len(self._restarts) >= MAX_RESTARTS:
            return False
        self._restarts.append(now)
        return True

    async def _start_service(self) -> bool:
        try:
            self.path = await self._launch(self.paths)
            return True
        except LaunchError as exc:
            state = LinkState(Link.failed, f"Служба не запустилась: {exc}", log_tail=exc.log_tail)
        except NotImplementedError:
            state = LinkState(Link.failed, "Эта сборка ещё не умеет запускать службу сама. Запустите её вручную.")
        except Exception as exc:  # a launcher bug must not kill the connection loop
            state = LinkState(Link.failed, f"Служба не запустилась: {exc or type(exc).__name__}")
        self._gave_up = True
        self._set(state)
        return False

    async def _relaunch(self) -> None:
        """A restart the user asked for: wait until the old service is gone, then start a new one."""
        self._set(LinkState(Link.connecting, "Перезапускаю службу…"))
        deadline = self._clock() + GONE_TIMEOUT_S
        while self._clock() < deadline:
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT_S):
                    await probe(self.path)
            except TimeoutError:
                continue
            except OSError:
                break
            await asyncio.sleep(0.1)
        self._restarting = False
        for _ in range(2):  # the socket closes a moment before the process releases its lock
            if await self._start_service():
                return
            await asyncio.sleep(self._retry_s)

    # ---- commands ----

    async def call(self, method: str, **params: Any) -> Any:
        client = self._client
        if client is None:
            raise ConnectionLost("нет связи со службой")
        async with asyncio.timeout(CALL_TIMEOUT_S):
            return await client.call(method, **params)

    def start(self) -> None:
        """The user asked to start or to try again: the restart budget begins anew."""
        self._restarts.clear()
        self._stopped = self._gave_up = False
        self._fresh = True
        self._wake.set()

    async def stop(self, force: bool = False) -> None:
        """Stop the service and leave it stopped. ApiError invalid_state: a step is running and not `force`."""
        await self._stop(force, restart=False)

    async def restart(self, force: bool = False) -> None:
        if not self.autostart:
            raise p.ApiError(p.INVALID_STATE, "адрес сокета задан вручную: перезапустите службу там, где запустили")
        await self._stop(force, restart=True)

    async def _stop(self, force: bool, restart: bool) -> None:
        # Set before the request: the connection may drop before the reply is handled here.
        self._stopped, self._restarting = not restart, restart
        try:
            if self._client is not None:
                await self.call(p.SERVICE_STOP, force=force)
            elif self.state.link == Link.mismatch:
                await raw_stop(self.path, force)
        except ConnectionError:
            pass  # it went down before the reply arrived
        except TimeoutError:
            self._stopped = self._restarting = False  # still there: if it crashes later, it must be restarted
            raise
        except p.ApiError as exc:
            self._stopped = self._restarting = False
            if exc.code == p.UNKNOWN_METHOD:
                raise p.ApiError(exc.code, "эта версия службы не умеет останавливаться по запросу: "
                                           "завершите её процесс вручную") from exc
            raise
        self._gave_up = False
        self._wake.set()

    # ---- reads made of several calls ----

    async def follow(self, attempt_id: int, deliver: Callable[[list[LogLine]], None], from_seq: int = 0) -> None:
        """Deliver the attempt's log in batches, in order, without gaps or repeats, until the attempt is over.

        Uses its own connection: a flood of lines must not hold up replies, nor a big diff the log.
        """
        next_seq, batch = from_seq, []

        def flush() -> None:
            nonlocal batch
            if batch:
                deliver(batch)
                batch = []

        async def flusher() -> None:
            while True:
                await asyncio.sleep(LOG_FLUSH_S)
                flush()

        timer = asyncio.create_task(flusher())
        try:
            while True:
                lines = follow_log(self.path, attempt_id, next_seq, max_reconnects=1, reconnect_delay=self._retry_s / 2)
                try:
                    async with contextlib.aclosing(lines):
                        async for line in lines:
                            next_seq = line.seq + 1
                            batch.append(line)
                            if len(batch) >= LOG_BATCH:
                                flush()
                    return
                except (OSError, ProtocolMismatch):
                    await asyncio.sleep(self._retry_s)
        finally:
            timer.cancel()
            flush()

    async def events_page(self, attempt_id: int, from_seq: int, file: str | None = None) -> p.EventPage:
        params = {"file": file} if file is not None else {}
        return p.EventPage.model_validate(
            await self.call(p.ATTEMPT_EVENTS, attempt_id=attempt_id, from_seq=from_seq, **params))

    async def last_events(self, attempt_id: int, count: int = 50) -> list[AttemptEvent]:
        """The end of the feed. Only forward reads exist, so the last seq is found by doubling and halving."""

        async def beyond(seq: int) -> bool:
            page = await self.call(p.ATTEMPT_EVENTS, attempt_id=attempt_id, from_seq=seq, limit=1)
            return not page["events"]

        high = 1
        while not await beyond(high):
            high *= 2
        low = high // 2  # something exists at or after `low`, nothing at or after `high`
        while high - low > 1:
            middle = (low + high) // 2
            low, high = (low, middle) if await beyond(middle) else (middle, high)
        found: list[AttemptEvent] = []
        seq = max(high - count, 0)
        while events := (page := await self.events_page(attempt_id, seq)).events:
            found += events
            seq = page.next_seq
        return found[-count:]
