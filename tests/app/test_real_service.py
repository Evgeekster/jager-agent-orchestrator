"""The app's session against the real service process, started by the real launcher.

The process is the real entry point and the real sandbox; only `claude` and the git host are fake
(tests/fakes/service_main.py). Everything it touches is below a temporary home, and the only processes
signalled are the ones the launcher started for this test.
"""
import asyncio
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_orchestrator import launcher
from agent_orchestrator.api import protocol as p
from agent_orchestrator.app.session import Link
from tests.conftest import FAKE_CLAUDE
from tests.e2e.conftest import project_toml
from tests.fakes.procs import alive

from .conftest import until
from .test_session import running

pytestmark = pytest.mark.e2e
REPO_ROOT = Path(__file__).parents[2]


@pytest.fixture
def started(paths, monkeypatch):
    """The processes the launcher has started, oldest first; all of them are gone when the test ends."""
    home = paths.config_file.parent.parent.parent
    children = []

    def popen(argv, *, env, **kw):
        assert argv[1:] == ["-m", "agent_orchestrator.service", "serve"]
        env = {k: v for k, v in env.items() if not k.startswith(("AO_", "FAKE_CLAUDE_"))}
        env |= {"HOME": str(home), "PYTHONPATH": str(REPO_ROOT), "FAKE_CLAUDE_SCENARIO": "sequence", "FAKE_CLAUDE_SLEEP": "60",
                "FAKE_CLAUDE_STATE_DIR": str(home / "fake"),
                "FAKE_CLAUDE_SEQUENCE": "slow,slow,edit,findings_none,findings_none"}
        children.append(subprocess.Popen([argv[0], "-m", "tests.fakes.service_main", "serve"], env=env, **kw))
        return children[-1]

    monkeypatch.setattr(launcher, "subprocess", SimpleNamespace(Popen=popen, DEVNULL=subprocess.DEVNULL))
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_text(
        f'claude_bin = "{FAKE_CLAUDE.resolve()}"\npoll_interval_s = 0.05\n'
        f'githost = "fake-file"\nfake_githost_path = "{home / "prs.json"}"\n')
    yield children
    for child in children:
        child.kill()
        child.wait()
        if child in launcher._children:
            launcher._children.remove(child)


async def ao(paths, *args) -> tuple[int, str]:
    """The user's terminal: the same directories, so the same service. It must not start one of its own."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("AO_")}
    env |= {"HOME": str(paths.config_file.parent.parent.parent), "XDG_CONFIG_HOME": str(paths.config_file.parent.parent),
            "XDG_STATE_HOME": str(paths.state_dir.parent), "XDG_RUNTIME_DIR": str(paths.socket.parent.parent)}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent_orchestrator.cli.main", *args, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out, _ = await asyncio.wait_for(proc.communicate(), 60)
    return proc.returncode, out.decode()


async def test_a_task_survives_a_stop_from_the_terminal_a_start_and_a_kill(paths, started, git_remote):
    async with running(paths) as s:
        await until(lambda: s.state.link == Link.online, 20)
        assert len(started) == 1

        form = paths.config_file.with_name("demo.toml")
        form.write_text(project_toml("demo", git_remote, [("tests", "make test")]))
        code, out = await ao(paths, "project", "save", str(form))
        assert code == 0, out
        [project] = (await s.call(p.PROJECT_LIST))["projects"]
        added = await s.call(p.TASK_ADD, project_id=project["id"], title="Изменение", description="Сделай",
                             acceptance_criteria=["есть"])
        task_id = added["task"]["id"]

        async def dev(number: int) -> dict:
            """The DEV attempt `number`, once it has written something."""
            for _ in range(400):
                attempts = (await s.call(p.TASK_GET, task_id=task_id))["attempts"]
                found = [a for a in attempts if a["step"] == "DEV" and a["number"] == number]
                if found and (await s.call(p.LOG_READ, attempt_id=found[0]["id"], from_seq=0))["lines"]:
                    return found[0]
                await asyncio.sleep(0.05)
            raise AssertionError(f"DEV#{number} wrote nothing: {paths.log_file.read_text()[-3000:]}")

        first = await dev(1)
        assert any(e.event == p.ATTEMPT_CHANGED and e.data["id"] == first["id"] for e in s.seen)
        lines = []
        follower = asyncio.create_task(s.follow(first["id"], lines.extend))
        await until(lambda: lines)

        # `ao service stop`: the service says so before it goes, and the app leaves it stopped
        code, out = await ao(paths, "service", "stop", "--force")
        assert code == 0, out
        await until(lambda: s.state.link == Link.stopped)
        assert not alive(started[0].pid)
        await asyncio.sleep(1.5)
        assert s.state.link == Link.stopped and len(started) == 1 and not paths.socket.exists()

        # the user starts it again: the interrupted step begins anew
        s.start()
        await until(lambda: s.state.link == Link.online, 20)
        assert len(started) == 2
        await dev(2)
        await asyncio.wait_for(follower, 20)  # the first attempt is over: its log ends by itself
        assert [x.seq for x in lines] == sorted({x.seq for x in lines})

        # a crash is not a stop: the app brings the service back without being asked
        s.states.clear()
        os.kill(started[1].pid, signal.SIGKILL)
        await until(lambda: s.state.link == Link.online and len(started) == 3, 20)
        assert Link.offline in [x.link for x in s.states] and Link.stopped not in [x.link for x in s.states]

        for _ in range(800):
            detail = await s.call(p.TASK_GET, task_id=task_id)
            if detail["task"]["state"] == "HUMAN":
                break
            await asyncio.sleep(0.05)
        assert detail["task"]["pr_url"], detail
        assert [(a["number"], a["status"]) for a in detail["attempts"] if a["step"] == "DEV"] == [
            (1, "interrupted"), (2, "interrupted"), (3, "finished")]
        assert len(started) == 3

        await s.stop(force=True)
        await until(lambda: s.state.link == Link.stopped and not alive(started[2].pid), 20)
