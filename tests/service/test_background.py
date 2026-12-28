"""The background service as a real process: started on demand, single, stoppable, never left behind."""
from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import ApiClient, ConnectionLost
from agent_orchestrator import launcher
from agent_orchestrator.launcher import LaunchError, ensure_running
from agent_orchestrator.paths import Paths
from agent_orchestrator.service.env_file import EnvFileError, read_env_file
from tests.fakes.procs import alive


async def status(socket) -> dict:
    async with ApiClient(socket) as c:
        return await c.call(p.SERVICE_STATUS)


async def gone(pid: int, timeout=15.0) -> None:
    deadline = time.monotonic() + timeout
    while alive(pid):
        assert time.monotonic() < deadline, f"service {pid} is still alive"
        await asyncio.sleep(0.05)


@pytest.fixture
def paths(tmp_path_factory):
    root = tmp_path_factory.mktemp("bg")
    got = Paths.from_env({"HOME": str(root), "XDG_RUNTIME_DIR": str(root / "r")})
    yield got
    # Exactly what this test started. A loser of the race may still be starting when the test ends and would take
    # the lock of a killed winner, so all of them go, not only the one named in the lock file.
    for child in launcher._children:
        child.kill()
        child.wait()
    launcher._children.clear()


async def test_starts_once_for_eight_clients_and_stops(paths):
    sockets = await asyncio.gather(*(ensure_running(paths) for _ in range(8)))
    assert set(sockets) == {paths.socket}
    pids = {(await status(paths.socket))["pid"] for _ in range(8)}
    assert len(pids) == 1
    [pid] = pids
    assert os.getsid(pid) == pid != os.getsid(0)  # its own session: closing the terminal does not end it
    assert stat.S_IMODE(paths.socket.stat().st_mode) == 0o600
    for d in (paths.state_dir, paths.socket.parent):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
    st = await status(paths.socket)
    assert st["protocol"] == p.PROTOCOL_VERSION and st["env_path"] == str(paths.env_file)
    assert st["missing_tokens"] == ["AO_GITHUB_TOKEN", "AO_TELEGRAM_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"]
    async with ApiClient(paths.socket) as c:
        with contextlib.suppress(ConnectionLost):
            assert await c.call(p.SERVICE_STOP, force=False) == {}
    await gone(pid)
    assert not paths.socket.exists()


async def test_after_kill_dash_nine_simultaneous_starts_give_one_service(paths):
    await ensure_running(paths)
    pid = (await status(paths.socket))["pid"]
    os.kill(pid, signal.SIGKILL)
    await gone(pid)
    assert paths.socket.exists()  # stale
    await asyncio.gather(*(ensure_running(paths) for _ in range(4)))
    assert (await status(paths.socket))["pid"] != pid


async def test_tokens_come_from_the_env_file_and_stay_out_of_the_log(paths):
    paths.env_file.parent.mkdir(parents=True)
    paths.env_file.write_text("# tokens\nCLAUDE_CODE_OAUTH_TOKEN='claude-value-0123456789'\nexport AO_GITHUB_TOKEN=gh-value-0123456789\nAO_TELEGRAM_TOKEN=\n")
    paths.env_file.chmod(0o600)
    await ensure_running(paths)
    st = await status(paths.socket)
    assert st["missing_tokens"] == ["AO_TELEGRAM_TOKEN"] and "value-0123" not in str(st)
    assert "value-0123" not in paths.log_file.read_text()
    assert stat.S_IMODE(paths.log_file.stat().st_mode) == 0o600


@pytest.mark.parametrize("breakage,text", [
    (lambda q: (q.env_file.write_text("AO_GITHUB_TOKEN=very-secret-value"), q.env_file.chmod(0o644)), "chmod 600"),
    (lambda q: q.config_file.write_text("run_as = ['x']\n"), "run_as"),
    (lambda q: q.config_file.write_text("poll_interval_s = 'x'\n"), "poll_interval_s"),
])
async def test_failed_start_shows_the_end_of_the_log(paths, breakage, text):
    paths.config_file.parent.mkdir(parents=True)
    breakage(paths)
    started = time.monotonic()
    with pytest.raises(LaunchError) as e:
        await ensure_running(paths)
    assert time.monotonic() - started < 9, "a dead service must not be waited for"
    assert text in e.value.log_tail + str(e.value) and "very-secret" not in e.value.log_tail


async def test_config_may_move_the_socket(paths, tmp_path_factory):
    other = tmp_path_factory.mktemp("s") / "x.sock"
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_text(f'socket_path = "{other}"\n')
    assert await ensure_running(paths) == other


async def test_service_quits_when_its_socket_disappears_or_is_replaced(paths):
    for replace in (False, True):
        await ensure_running(paths)
        pid = (await status(paths.socket))["pid"]
        r, w = await asyncio.open_unix_connection(str(paths.socket))
        w.write(p.encode(p.Request(id=1, method=p.SUBSCRIBE)))
        await r.readline(), await r.readline()
        paths.socket.unlink()
        if replace:
            paths.socket.write_text("not ours")
        await gone(pid)
        assert await r.read() == b"", "nobody asked for this stop: clients should start the service again"
        w.close()
        paths.socket.unlink(missing_ok=True)


async def test_stop_while_clients_reconnect_in_a_loop(paths):
    await ensure_running(paths)
    pid = (await status(paths.socket))["pid"]
    done = asyncio.Event()

    async def pester():
        while not done.is_set():
            with contextlib.suppress(Exception):
                async with ApiClient(paths.socket) as c:
                    await c.call(p.SUBSCRIBE)
                    await c.call(p.PROJECT_LIST)
            await asyncio.sleep(0)

    clients = [asyncio.create_task(pester()) for _ in range(20)]
    await asyncio.sleep(0.3)
    async with ApiClient(paths.socket) as c:
        with contextlib.suppress(ConnectionLost):
            await c.call(p.SERVICE_STOP)
    await gone(pid)
    done.set()
    await asyncio.gather(*clients)


HANG = """
import asyncio, sys, time
from agent_orchestrator.service import __main__ as entry
from agent_orchestrator.service.service import Service
entry.STOP_DEADLINE_S = 1.0
class Hanging(Service):
    def close(self):
        time.sleep(300)
entry.Service = Hanging
sys.exit(entry.main(["serve", "--config", sys.argv[1]]))
"""


async def test_a_hanging_component_cannot_hold_the_lock(tmp_path_factory):
    root = tmp_path_factory.mktemp("h")
    cfg = root / "config.toml"
    cfg.write_text("".join(f'{k} = "{root / v}"\n' for k, v in (
        ("db_path", "s.db"), ("socket_path", "a.sock"), ("clone_root", "c"), ("mirror_root", "m"))))
    proc = subprocess.Popen([sys.executable, "-c", HANG, str(cfg)], stderr=subprocess.PIPE)
    try:
        for _ in range(200):
            if (root / "a.sock").exists():
                break
            await asyncio.sleep(0.05)
        second = subprocess.run([sys.executable, "-m", "agent_orchestrator.service", "serve", "--config", str(cfg)],
                                capture_output=True, text=True, timeout=20)
        assert second.returncode == 3 and "уже запущен" in second.stderr
        proc.terminate()
        assert await asyncio.to_thread(proc.wait, 10) != 0
    finally:
        proc.kill()
        proc.communicate()


def test_env_file_rules(tmp_path):
    f = tmp_path / "env"
    assert read_env_file(f) == {}
    f.write_text("A=1\n\n# c\nexport B = \"two words\"\nC='x'\nbroken line\nD=\n")
    f.chmod(0o600)
    assert read_env_file(f) == {"A": "1", "B": "two words", "C": "x", "D": ""}
    for mode in (0o640, 0o604, 0o620):
        f.chmod(mode)
        with pytest.raises(EnvFileError, match="chmod 600"):
            read_env_file(f)


async def test_stop_is_refused_while_a_step_runs_unless_forced(cfg, sandbox, git_remote, fake_claude_env):
    from agent_orchestrator.api.protocol import ApiError
    from agent_orchestrator.models import AttemptStatus
    from agent_orchestrator.service.service import Service
    from tests.service.conftest import setup_project

    fake_claude_env("slow", FAKE_CLAUDE_SLEEP="60")
    service = Service(cfg, sandbox=sandbox, githost_factory=object, notifier_factory=lambda project: None)
    stop = asyncio.Event()
    run = asyncio.create_task(service.run(stop))
    try:
        while not cfg.socket_path.exists():
            await asyncio.sleep(0.02)
        assert (await service.service_status()).running_task_id is None
        project = await setup_project(service, git_remote)
        task = await service.add_task(project.id, "t", "d", ["c"])
        while (st := await service.service_status()).running_attempt_id is None:
            await asyncio.sleep(0.02)
        assert st.running_task_id == task.id
        with pytest.raises(ApiError) as e:
            await service.stop_service(False)
        assert e.value.code == "invalid_state" and not stop.is_set()
        await service.stop_service(True)
        await asyncio.wait_for(run, 15)
        assert service.db.list_attempts(task.id)[-1].status is not AttemptStatus.finished
    finally:
        stop.set()
        await asyncio.wait({run}, timeout=15)
        service.close()


@pytest.mark.parametrize("how", ["request", "signal"])
async def test_clients_hear_that_the_service_stops_on_purpose(paths, how):
    import json

    await ensure_running(paths)
    pid = (await status(paths.socket))["pid"]
    readers = []
    for i in range(5):
        r, w = await asyncio.open_unix_connection(str(paths.socket))
        assert json.loads(await r.readline())["event"] == p.HELLO
        w.write(p.encode(p.Request(id=1, method=p.SUBSCRIBE)))
        assert p.SERVICE_STOPPING in json.loads(await r.readline())["result"]["subscribed"]
        readers.append((r, w))  # a collected writer closes its connection
    if how == "signal":
        os.kill(pid, signal.SIGTERM)
    else:
        async with ApiClient(paths.socket) as c:
            await c.call(p.SERVICE_STOP)
    for r, w in readers:
        rest = await asyncio.wait_for(r.read(), 15)
        assert json.loads(rest.splitlines()[-1]) == {"event": "service_stopping", "data": {}}
    await gone(pid)


async def test_version_is_that_of_the_installed_package(paths):
    from importlib.metadata import version

    await ensure_running(paths)
    async with ApiClient(paths.socket) as c:
        assert c.service_version == version("agent-orchestrator") == (await c.call(p.SERVICE_STATUS))["version"]


async def test_a_loser_of_the_race_does_not_start_later(paths, monkeypatch):
    """It was slow to start and somebody else's service answered: it must not take the lock once that one stops."""
    socket = await ensure_running(paths)
    slow = subprocess.Popen(["sleep", "60"])
    launcher._children.append(slow)
    launcher._drop_loser(slow, socket)
    assert slow.wait(5) == -signal.SIGTERM
    winner = launcher._children[0]
    launcher._drop_loser(winner, socket)
    assert winner.poll() is None and (await status(socket))["pid"] == winner.pid


@pytest.mark.parametrize("damage,told", [("garbage", "повреждён"), ("schema", "схему 99"), ("directory", "не открывается")])
async def test_a_database_that_cannot_be_used_is_told_in_words(paths, damage, told):
    paths.state_dir.mkdir(parents=True)
    if damage == "garbage":
        paths.db.write_bytes(b"garbage" * 1000)
    elif damage == "directory":
        paths.db.mkdir()
    else:
        import sqlite3

        with contextlib.closing(sqlite3.connect(paths.db)) as c:
            c.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT); INSERT INTO meta VALUES ('schema_version', '99')")
    with pytest.raises(LaunchError) as e:
        await ensure_running(paths)
    assert told in e.value.log_tail and "Traceback" not in e.value.log_tail and len(e.value.log_tail.splitlines()) == 1


async def test_a_socket_path_the_kernel_refuses_is_told_in_words(tmp_path):
    long = Paths.from_env({"HOME": str(tmp_path / ("x" * 100))})
    with pytest.raises(LaunchError, match="слишком длинный.*socket_path"):
        await ensure_running(long)
