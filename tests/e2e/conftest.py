"""Harness for end-to-end tests: the real `agent-orchestrator serve` process with fakes only.

Safety: the only process a test signals is the service it started itself (own session, own
process group); the finalizer terminates and then kills exactly that group.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import ApiClient
from tests.conftest import FAKE_CLAUDE, _git

DEFAULT_TIMEOUT_S = 40.0
REPO_ROOT = Path(__file__).parents[2]
# SECURITY has no executor yet: by default the service runs with a stub that passes. Production has no such switch.
STUB_SECURITY_ENTRY = "tests.fakes.service_main"
PRODUCTION_ENTRY = "agent_orchestrator.service"


def project_toml(name: str, remote: Path, checks: list[tuple[str, str]], repo: str = "owner/demo") -> str:
    check_tables = "".join(
        f'\n[[checks]]\nname = "{n}"\ncommand = "{c}"\ntimeout_s = 30\n' for n, c in checks
    )
    return f"""[project]
name = "{name}"
repo = "{repo}"
remote_url = "{remote}"
base_branch = "main"
enabled_steps = ["DEV", "CHECKS", "REVIEW", "SECURITY", "PUBLISH"]
{check_tables}
[[agents]]
name = "dev"
role = "dev"
model = "claude-sonnet-4-5"
prompt = "Implement the task."
allowed_tools = ["Read", "Edit", "Write"]
timeout_s = 120

[[agents]]
name = "reviewer"
role = "reviewer"
model = "claude-opus-4-5"
prompt = "Review the diff."
allowed_tools = ["Read"]
timeout_s = 120

[[agents]]
name = "security"
role = "security"
model = "claude-opus-4-5"
prompt = "Look for vulnerabilities."
allowed_tools = ["Read"]
timeout_s = 120
"""


class Harness:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.entry = STUB_SECURITY_ENTRY
        self.socket = root / "api.sock"
        self.config_path = root / "config.toml"
        self.prs_path = root / "prs.json"
        self.clone_root = root / "clones"
        self.fake_state = root / "fake_claude_state"
        self.proc: subprocess.Popen | None = None
        self._log_files: list[Path] = []
        self.config_path.write_text(
            f'db_path = "{root / "state.db"}"\nsocket_path = "{self.socket}"\n'
            f'clone_root = "{self.clone_root}"\nmirror_root = "{root / "mirrors"}"\n'
            f'claude_bin = "{FAKE_CLAUDE.resolve()}"\npoll_interval_s = 0.05\n'
            f'githost = "fake-file"\nfake_githost_path = "{self.prs_path}"\n'
        )

    # --- process -------------------------------------------------------------------
    def start(self, scenario: str = "ok", **fake_env: str) -> None:
        assert self.proc is None or self.proc.poll() is not None, "service already running"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AO_", "FAKE_CLAUDE_"))}
        env.update(FAKE_CLAUDE_SCENARIO=scenario, FAKE_CLAUDE_STATE_DIR=str(self.fake_state), **fake_env)
        log = self.root / f"service-{len(self._log_files)}.log"
        self._log_files.append(log)
        with open(log, "wb") as out:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", self.entry, "serve", "--config", str(self.config_path)],
                env=env, cwd=REPO_ROOT, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
            )

    def service_log(self) -> str:
        return "\n".join(f.read_text(errors="replace")[-3000:] for f in self._log_files if f.exists())

    def kill9(self) -> None:
        """SIGKILL the service process itself (not its group): a crash, not a shutdown."""
        assert self.proc is not None
        self.proc.kill()
        self.proc.wait(timeout=10)

    def stop(self) -> None:
        """Terminate the service we started, then kill its whole process group."""
        proc, self.proc = self.proc, None
        if proc is None:
            return
        pgid = proc.pid  # start_new_session=True made it the leader of its own group
        if proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            # Leftovers still in the service's own group (e.g. a git child orphaned by kill9). A fake
            # claude or check is not among them: the service starts those with start_new_session, so
            # they lead groups of their own and this killpg never reaches them.
            os.killpg(pgid, signal.SIGKILL)
        proc.wait(timeout=10)

    # --- talking to it -------------------------------------------------------------
    async def ready(self, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            assert self.proc is not None and self.proc.poll() is None, f"service exited:\n{self.service_log()}"
            client = ApiClient(self.socket)
            try:
                await client.connect()
                await client.close()
                return
            except (ConnectionError, FileNotFoundError):
                pass
            if time.monotonic() > deadline:
                raise AssertionError(f"service not ready after {timeout}s:\n{self.service_log()}")
            await asyncio.sleep(0.05)

    async def start_ready(self, scenario: str = "ok", **fake_env: str) -> None:
        self.start(scenario, **fake_env)
        await self.ready()

    async def ao(self, *args: str, check: bool = True) -> str:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "agent_orchestrator.cli.main", "--socket", str(self.socket), *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), 30)
        if check:
            assert proc.returncode == 0, f"ao {args} failed: {err.decode()}"
        return out.decode()

    async def save_project(self, name: str, remote: Path, checks: list[tuple[str, str]], repo: str = "owner/demo") -> int:
        path = self.root / f"{name}.toml"
        path.write_text(project_toml(name, remote, checks, repo))
        await self.ao("project", "save", str(path))
        async with ApiClient(self.socket) as c:
            projects = (await c.call(p.PROJECT_LIST))["projects"]
        return next(x["id"] for x in projects if x["name"] == name)

    async def add_task(self, project_id: int, title: str = "Add change") -> int:
        async with ApiClient(self.socket) as c:
            r = await c.call(
                p.TASK_ADD, project_id=project_id, title=title, description="Make a change",
                acceptance_criteria=["the change exists"],
            )
        return r["task"]["id"]

    async def detail(self, task_id: int) -> dict:
        async with ApiClient(self.socket) as c:
            return await c.call(p.TASK_GET, task_id=task_id)

    async def call(self, method: str, **params):
        async with ApiClient(self.socket) as c:
            return await c.call(method, **params)

    async def wait_for(self, task_id: int, pred: Callable[[dict], bool], what: str, timeout: float = DEFAULT_TIMEOUT_S) -> dict:
        deadline = time.monotonic() + timeout
        d: dict = {}
        while time.monotonic() < deadline:
            assert self.proc is not None and self.proc.poll() is None, f"service died:\n{self.service_log()}"
            d = await self.detail(task_id)
            if pred(d):
                return d
            await asyncio.sleep(0.05)
        raise AssertionError(f"timeout waiting for {what}; last: {json.dumps(d, default=str)[:1500]}\n{self.service_log()}")

    async def wait_state(self, task_id: int, state: str, timeout: float = DEFAULT_TIMEOUT_S) -> dict:
        return await self.wait_for(task_id, lambda d: d["task"]["state"] == state, f"state {state}", timeout)

    async def wait_dev_logging(self, task_id: int, number: int = 1) -> dict:
        """The DEV attempt `number` is running and has produced log lines; returns the attempt."""
        attempt: dict = {}

        def running(d: dict) -> bool:
            nonlocal attempt
            for a in d["attempts"]:
                if a["step"] == "DEV" and a["number"] == number and a["status"] == "running":
                    attempt = a
                    return True
            return False

        await self.wait_for(task_id, running, f"DEV#{number} running")
        for _ in range(400):
            if (await self.call(p.LOG_READ, attempt_id=attempt["id"], from_seq=0))["lines"]:
                return attempt
            await asyncio.sleep(0.05)
        raise AssertionError(f"DEV#{number} produced no log lines:\n{self.service_log()}")

    def prs(self) -> list[dict]:
        return json.loads(self.prs_path.read_text()) if self.prs_path.exists() else []

    def clone(self, project_name: str, task_id: int) -> Path:
        return self.clone_root / project_name / f"task-{task_id}"


@pytest.fixture
def harness():
    root = Path(tempfile.mkdtemp(prefix="ao-e2e-"))  # short: AF_UNIX paths are limited to ~108 bytes
    h = Harness(root)
    try:
        yield h
    finally:
        h.stop()
        shutil.rmtree(root, ignore_errors=True)


def make_remote(path: Path, readme: str, makefile: str) -> Path:
    """A bare repo whose `main` has README.md and a Makefile (like the git_remote fixture)."""
    bare, seed = path / "remote.git", path / "seed"
    bare.mkdir(parents=True)
    seed.mkdir()
    _git(bare, "init", "--bare", "-b", "main")
    _git(seed, "init", "-b", "main")
    (seed / "README.md").write_text(readme)
    (seed / "Makefile").write_text(makefile)
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "push", str(bare), "main")
    return bare


def git_out(bare: Path, *args: str) -> str:
    return subprocess.run(
        ["git", f"--git-dir={bare}", *args], check=True, capture_output=True, text=True
    ).stdout
