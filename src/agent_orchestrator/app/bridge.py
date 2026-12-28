"""Runs the asyncio Session on its own thread and brings its results to the UI thread.

Every callback given here is called in the UI thread, and never after its owner is deleted or the call cancelled.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any

import shiboken6
from PySide6.QtCore import QObject, Qt, Signal, Slot

from agent_orchestrator.api import protocol as p
from agent_orchestrator.models import LogLine

from .session import LinkState, Session

SHUTDOWN_S = 3.0


@dataclass(frozen=True)
class Failure:
    text: str
    code: str = p.INTERNAL
    unknown: bool = False  # the connection was lost while waiting: the request may have been carried out


def failure(exc: BaseException) -> Failure:
    if isinstance(exc, p.ApiError):
        return Failure(exc.message, exc.code)
    if isinstance(exc, TimeoutError):
        return Failure("Служба не ответила вовремя", unknown=True)
    if isinstance(exc, OSError):
        return Failure("Связь со службой потеряна", unknown=True)
    return Failure(f"Не удалось прочитать ответ службы ({type(exc).__name__})")


class Call:
    """A request in flight. `cancel` drops the answer; it does not undo what the service did."""

    def __init__(self, owner: QObject) -> None:
        self._owner = owner
        self._future: Future[Any] | None = None
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True
        if self._future is not None:
            self._future.cancel()

    @property
    def wanted(self) -> bool:
        return not self.cancelled and shiboken6.isValid(self._owner)


class Bridge(QObject):
    link_changed = Signal(object)  # LinkState
    event = Signal(object)  # p.Event
    _posted = Signal(object)

    def __init__(self, make_session: Callable[..., Session], parent: QObject | None = None) -> None:
        """`make_session(on_state=..., on_event=...)` builds the session on the worker thread."""
        super().__init__(parent)
        self._posted.connect(self._run_posted, Qt.ConnectionType.QueuedConnection)
        self._make = make_session
        self._loop = asyncio.new_event_loop()
        self._session: Session | None = None
        self._main: asyncio.Task[None] | None = None
        self._ready = threading.Event()
        self._closed = False
        self._thread = threading.Thread(target=self._work, name="ao-session", daemon=True)

    def start(self) -> None:
        self._thread.start()
        self._ready.wait()

    def close(self) -> None:
        """Drop the connection. The service and its agents keep running."""
        if self._closed or not self._thread.is_alive():
            return
        self._closed = True
        self._loop.call_soon_threadsafe(self._cancel_all)
        self._thread.join(SHUTDOWN_S)

    # ---- worker thread ----

    def _work(self) -> None:
        async def main() -> None:
            self._session = self._make(
                on_state=lambda state: self._post(lambda: self.link_changed.emit(state)),
                on_event=lambda event: self._post(lambda: self.event.emit(event)),
            )
            self._ready.set()
            await self._session.run()

        asyncio.set_event_loop(self._loop)
        self._main = self._loop.create_task(main())
        try:
            self._loop.run_until_complete(asyncio.gather(self._main, return_exceptions=True))
            left = asyncio.all_tasks(self._loop)
            for task in left:
                task.cancel()
            self._loop.run_until_complete(asyncio.gather(*left, return_exceptions=True))
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
        finally:
            self._ready.set()
            self._loop.close()

    def _cancel_all(self) -> None:
        if self._main is not None:
            self._main.cancel()  # _work then cancels the calls that are left

    def _post(self, fn: Callable[[], None]) -> None:
        if not self._closed:
            self._posted.emit(fn)

    @Slot(object)
    def _run_posted(self, fn: Callable[[], None]) -> None:
        if not self._closed:
            fn()

    # ---- for the UI thread ----

    @property
    def link(self) -> LinkState:
        assert self._session is not None
        return self._session.state

    @property
    def autostart(self) -> bool:
        return self._session is not None and self._session.autostart

    @property
    def socket(self) -> str:
        return str(self._session.path) if self._session is not None else ""

    def run(
        self, owner: QObject, work: Callable[[Session], Awaitable[Any]],
        ok: Callable[[Any], None] | None = None, failed: Callable[[Failure], None] | None = None,
    ) -> Call:
        """Run `work(session)` on the worker thread, then `ok(result)` or `failed(Failure)` in this one."""
        call = Call(owner)

        def finish(fn: Callable[[Any], None] | None, value: Any) -> None:
            self._post(lambda: fn(value) if fn is not None and call.wanted else None)

        async def body() -> None:
            assert self._session is not None
            try:
                result = await work(self._session)
            except Exception as exc:
                finish(failed, failure(exc))
            else:
                finish(ok, result)

        self._submit(call, body())
        return call

    def request(
        self, owner: QObject, method: str, params: dict[str, Any], parse: Callable[[Any], Any],
        ok: Callable[[Any], None] | None = None, failed: Callable[[Failure], None] | None = None,
    ) -> Call:
        """One protocol call; `parse` runs on the worker thread, so a big reply does not stall the window."""

        async def work(session: Session) -> Any:
            return parse(await session.call(method, **params))

        return self.run(owner, work, ok, failed)

    def follow(
        self, owner: QObject, attempt_id: int, show: Callable[[LogLine], list[str]], lines: Callable[[list[str]], None],
        done: Callable[[], None], failed: Callable[[Failure], None],
    ) -> Call:
        """Live log of an attempt until it ends or the call is cancelled. `show` makes rows, on the worker thread."""
        call = Call(owner)

        def deliver(batch: list[LogLine]) -> None:
            text = [row for line in batch for row in show(line)]
            self._post(lambda: lines(text) if call.wanted else None)

        async def body() -> None:
            assert self._session is not None
            try:
                await self._session.follow(attempt_id, deliver)
            except Exception as exc:
                error = failure(exc)
                self._post(lambda: failed(error) if call.wanted else None)
            else:
                self._post(lambda: done() if call.wanted else None)

        self._submit(call, body())
        return call

    def start_service(self) -> None:
        if self._session is not None and not self._closed:
            self._loop.call_soon_threadsafe(self._session.start)

    def _submit(self, call: Call, coro: Coroutine[Any, Any, None]) -> None:
        if self._closed or self._loop.is_closed():
            coro.close()
            return
        call._future = asyncio.run_coroutine_threadsafe(coro, self._loop)
