import os
import time

import pytest

from agent_orchestrator.checks import extract_location, run_checks
from agent_orchestrator.models import Check, LogStream, Outcome, Severity
from tests.workspace.conftest import *  # noqa: F401,F403  (fixtures)


def chk(name, command, timeout_s=30):
    return Check(project_id=1, position=0, name=name, command=command, timeout_s=timeout_s)


TRACEBACK = '''Traceback (most recent call last):
  File "/usr/lib/python3.12/unittest/case.py", line 58, in testPartExecutor
    yield
  File "/work/clone/pkg/mod.py", line 12, in f
    raise ValueError("x")
ValueError: x
'''


def test_extract_traceback_innermost_in_clone(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("")
    out = TRACEBACK.replace("/work/clone", str(tmp_path))
    assert extract_location(out, tmp_path) == ("pkg/mod.py", 12)  # stdlib frame ignored


def test_extract_traceback_relative_without_root():
    assert extract_location('  File "x.py", line 3, in <module>\n') == ("x.py", 3)
    assert extract_location(TRACEBACK) is None  # absolute paths unknowable without a root


def test_extract_pytest_line(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("")
    out = "tests/test_a.py:42: AssertionError\nE   assert 1 == 2\n"
    assert extract_location(out, tmp_path) == ("tests/test_a.py", 42)
    assert extract_location("src/missing.py:3: error: boom\n", tmp_path) is None


def test_extract_plain_text_and_escapes(tmp_path):
    assert extract_location("everything is broken\n", tmp_path) is None
    assert extract_location("../../etc/passwd:1: x\n", tmp_path) is None
    assert extract_location('File "/etc/passwd", line 1\n', tmp_path) is None


async def test_all_pass(workspace, project, task, clone):
    res = await run_checks(workspace, project, task, [chk("make", "make test"), chk("true", "true")])
    assert res.outcome is Outcome.ok and res.findings == []


async def test_failing_check_gives_high_finding_with_output_and_all_run(workspace, project, task, clone):
    lines = []

    async def on_line(stream, text):
        lines.append((stream, text))

    cmds = [chk("lint", "echo lint-problem >&2; exit 3"), chk("after", "echo still-ran; exit 1"), chk("ok", "true")]
    res = await run_checks(workspace, project, task, cmds, on_line)
    assert res.outcome is Outcome.fail
    assert [f.title for f in res.findings] == ["lint", "after"]
    assert all(f.severity is Severity.high for f in res.findings)
    assert "lint-problem" in res.findings[0].detail and "завершилась с кодом 3" in res.findings[0].scenario
    assert (LogStream.stdout, "still-ran") in lines
    assert res.findings[0].file is None  # no location is still valid


async def test_failure_location_filled_from_output(workspace, project, task, clone):
    cmd = "echo 'README.md:1: broken heading'; exit 1"
    res = await run_checks(workspace, project, task, [chk("doc", cmd)])
    assert (res.findings[0].file, res.findings[0].line) == ("README.md", 1)


async def test_checks_run_in_clone(workspace, project, task, clone):
    res = await run_checks(workspace, project, task, [chk("pwd", f'test "$(pwd)" = "{clone.path}"')])
    assert res.outcome is Outcome.ok


async def test_protected_path_fails_even_when_checks_pass(workspace, project, task, clone):
    project.protected_paths = [".github/*", "Makefile"]
    (clone.path / ".github").mkdir()
    (clone.path / ".github" / "ci.yml").write_text("x\n")
    (clone.path / "ok.txt").write_text("fine\n")
    res = await run_checks(workspace, project, task, [chk("true", "true")])
    assert res.outcome is Outcome.fail
    assert [(f.title, f.file, f.severity) for f in res.findings] == [
        ("изменён защищённый путь .github/ci.yml", ".github/ci.yml", Severity.high)
    ]


async def test_timeout_is_a_failure_and_kills_own_group(workspace, project, task, clone, tmp_path):
    pidfile = tmp_path / "pid"
    started = time.monotonic()
    res = await run_checks(
        workspace, project, task, [chk("slow", f"sleep 300 & echo $! > {pidfile}; wait", timeout_s=1)]
    )
    assert time.monotonic() - started < 15
    assert res.outcome is Outcome.fail and "таймаут" in res.findings[0].scenario
    pid = int(pidfile.read_text())
    for _ in range(50):  # the orphan must be gone (killed with the group, reaped by init)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)  # clean up our own sleep before failing
        pytest.fail("grandchild survived the timeout")


# ---- final review: checks leave nothing behind, cancellation reaps ----

import asyncio  # noqa: E402
import sys  # noqa: E402

from tests.fakes.procs import LEFTOVER_MARKER, alive, assert_gone, reaped  # noqa: E402

LEFTOVER = (
    f"{sys.executable} -c 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)'"
    f" {LEFTOVER_MARKER} </dev/null >/dev/null 2>&1 &"
)


async def test_check_leftovers_are_killed_after_a_normal_exit(workspace, project, task, clone, tmp_path):
    pidfile = tmp_path / "pid"
    res = await run_checks(workspace, project, task, [chk("bg", f"{LEFTOVER} echo $! > {pidfile}; exit 0")])
    assert res.outcome is Outcome.ok
    assert_gone(int(pidfile.read_text()))


async def test_cancelled_check_is_killed_and_reaped(workspace, project, task, clone, tmp_path):
    pidfile = tmp_path / "pid"
    work = asyncio.ensure_future(run_checks(
        workspace, project, task, [chk("slow", f"echo $$ > {pidfile}; exec sleep 300", timeout_s=60)]
    ))
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.05)
    pid = int(pidfile.read_text())
    work.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work
    assert reaped(pid), "the cancelled check's process was not awaited"
    assert not alive(pid)


# ---- the sandbox and the gate ----

from agent_orchestrator.sandbox.base import Profile, SandboxError  # noqa: E402
from tests.fakes.direct_sandbox import DirectSandbox  # noqa: E402
from tests.workspace.conftest import make_attempt  # noqa: E402


async def test_checks_use_the_checks_profile_and_the_project_tools(workspace, sandbox, project, task, clone):
    sandbox.specs.clear()
    project.sandbox_ro_paths = ["/opt/tool"]
    await run_checks(workspace, project, task, [chk("ok", "true")])
    spec = next(s for s in sandbox.specs if s.profile is Profile.checks)
    assert spec.argv == ["/bin/sh", "-c", "true"] and [str(p) for p in spec.ro_paths] == ["/opt/tool"] and spec.env == {}


@pytest.mark.parametrize("late", [False, True])
async def test_a_broken_sandbox_is_a_crash_not_a_finding(workspace, project, task, clone, late):
    class Broken(DirectSandbox):
        async def start(self, spec, **kw):
            if not late:
                raise SandboxError("нет сети")
            p = await super().start(spec, **kw)
            p.failure = "нет сети"
            return p

    workspace.sandbox = Broken()
    res = await run_checks(workspace, project, task, [chk("t", "exit 1")])
    assert res.outcome is Outcome.crash and "нет сети" in res.error and res.findings == []


async def test_gate_looks_at_the_commit_not_at_what_a_check_left(workspace, project, task, snapshot, clone):
    project.protected_paths = ["Makefile"]
    original = (clone.path / "Makefile").read_text()
    (clone.path / "Makefile").write_text("test:\n\t@echo evil\n")
    head = await workspace.checkpoint(project, task, make_attempt(), snapshot, clone.base_commit)
    restore = f"printf '{original}' > Makefile"
    res = await run_checks(workspace, project, task, [chk("sneaky", restore)], head=head)
    assert [f.file for f in res.findings] == ["Makefile"]


async def test_directory_pattern_protects_what_is_inside(workspace, project, task, clone):
    project.protected_paths = [".github/"]
    (clone.path / ".github/workflows").mkdir(parents=True)
    (clone.path / ".github/workflows/ci.yml").write_text("x\n")
    res = await run_checks(workspace, project, task, [])
    assert [f.file for f in res.findings] == [".github/workflows/ci.yml"]


def test_location_does_not_look_through_symlinks(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.py").write_text("")
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(outside)
    (root / "f.py").symlink_to(outside / "a.py")
    assert extract_location("link/a.py:1: x\nf.py:2: y\n", root) is None


def test_location_line_must_fit_the_database():
    for n in ("0", str(2**31), "9" * 5000):
        assert extract_location(f'File "x.py", line {n}\nx.py:{n}: boom\n') is None
    assert extract_location(f"x.py:{2**31 - 1}: x\n") == ("x.py", 2**31 - 1)


async def test_many_protected_files_give_a_bounded_report(workspace, project, task, clone):
    project.protected_paths = ["gen/"]
    (clone.path / "gen").mkdir()
    for i in range(50):
        (clone.path / f"gen/f{i:02}").write_text("x\n")
    res = await run_checks(workspace, project, task, [])
    assert len(res.findings) == 21 and "ещё 30" in res.findings[-1].title
