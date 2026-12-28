import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"  # assigned, not defaulted: tests never reach the real display

import asyncio
import threading
import time
from pathlib import Path

import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.server import ApiServer
from agent_orchestrator.paths import Paths
from tests.fakes.fake_service import FakeService


@pytest.fixture(autouse=True)
def private_dirs(tmp_path, monkeypatch):
    for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.delenv("AO_SOCKET", raising=False)


@pytest.fixture
def paths(tmp_path_factory) -> Paths:
    root = tmp_path_factory.mktemp("s")  # short: AF_UNIX paths are limited to ~108 bytes
    return Paths.from_env({"HOME": str(root), "XDG_RUNTIME_DIR": str(root)})


class Host:
    """FakeService behind the real ApiServer on a loop of its own, like a separate process."""

    def __init__(self, socket: Path) -> None:
        self.socket = socket
        socket.parent.mkdir(parents=True, exist_ok=True)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.fake: FakeService = self.run(self._make())
        self.server: ApiServer | None = None
        self.starts = 0

    async def _make(self) -> FakeService:
        return FakeService()

    def run(self, coro, timeout=10):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def do(self, fn, *args, **kw):
        """Call `fn` on the service's loop, where the event bus may be touched."""
        async def call():
            return fn(*args, **kw)
        return self.run(call())

    def up(self) -> None:
        self.server = ApiServer(self.socket, self.fake, self.fake.bus)
        self.run(self.server.start())
        self.starts += 1

    def down(self) -> None:
        server, self.server = self.server, None
        if server is not None:
            self.run(server.stop())

    @staticmethod
    async def _cancel_rest() -> None:
        rest = asyncio.all_tasks() - {asyncio.current_task()}
        for task in rest:
            task.cancel()
        await asyncio.gather(*rest, return_exceptions=True)

    async def launch(self, paths) -> Path:
        """Stands in for ensure_running."""
        if self.server is None:
            await asyncio.to_thread(self.up)
        return self.socket

    def close(self) -> None:
        self.down()
        self.run(self._cancel_rest())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


@pytest.fixture
def host(paths):
    h = Host(paths.socket)
    yield h
    h.close()


async def until(check, timeout=5.0):
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "condition not reached"
        await asyncio.sleep(0.01)


def slow(ui, monkeypatch, name, delay=0.0, fail=None):
    """Delay or break one method of the service; returns the list its calls are recorded in."""
    real, calls = getattr(ui.host.fake, name), []

    async def method(*args, **kw):
        calls.append(args)
        await asyncio.sleep(delay)
        if fail:
            raise p.ApiError(p.INTERNAL, fail)
        return await real(*args, **kw)

    monkeypatch.setattr(ui.host.fake, name, method)
    return calls


# ---- the window ----

class Ui:
    """A MainWindow on FakeService. Nothing here opens links or modal dialogs: they are recorded."""

    def __init__(self, host: Host, paths: Paths, **session) -> None:
        from functools import partial

        from agent_orchestrator.app.bridge import Bridge
        from agent_orchestrator.app.main_window import MainWindow
        from agent_orchestrator.app.session import Session
        from agent_orchestrator.app.store import Store

        self.host = host
        self.opened: list[str] = []
        self.asked: list[tuple] = []  # (title, text, action, accepted)
        self.bridge = Bridge(partial(Session, paths, **{"launch": host.launch, "retry_s": 0.02, **session}))
        self.bridge.start()
        self.store = Store(self.bridge)
        self.window = MainWindow(self.store, self.opened.append, lambda parent, *rest: self.asked.append(rest))
        self.window.show()

    def pump(self, seconds: float = 0.05) -> None:
        from PySide6.QtWidgets import QApplication

        end = time.monotonic() + seconds
        while time.monotonic() < end:
            QApplication.processEvents()
            time.sleep(0.002)

    def wait(self, check, timeout: float = 5.0) -> None:
        end = time.monotonic() + timeout
        while not check():
            assert time.monotonic() < end, "condition not reached"
            self.pump(0.005)

    def ready(self):
        self.wait(lambda: self.store.loaded and self.store.running and self.store.status
                  and len(self.store.agents) == 2)
        return self

    def card(self, task_id: int):
        self.window.show_task(task_id)
        card = self.window.card
        self.wait(lambda: card.detail is not None and card.detail.task.id == task_id)
        return card

    def close(self) -> None:
        self.bridge.close()
        self.window.deleteLater()
        self.pump(0.02)


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    return app


@pytest.fixture
def make_ui(qapp, host, paths):
    made = []

    def make(**session) -> Ui:
        made.append(Ui(host, paths, **session))
        return made[-1]

    yield make
    for ui in made:
        ui.close()


@pytest.fixture
def ui(make_ui):
    return make_ui().ready()
