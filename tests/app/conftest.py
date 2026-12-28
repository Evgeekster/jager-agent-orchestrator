import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"  # assigned, not defaulted: tests never reach the real display

import asyncio
import threading
import time
from pathlib import Path

import pytest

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

    async def launch(self, paths) -> Path:
        """Stands in for ensure_running."""
        if self.server is None:
            await asyncio.to_thread(self.up)
        return self.socket

    def close(self) -> None:
        self.down()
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
