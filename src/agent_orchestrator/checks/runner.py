"""Project checks: shell commands run as the agent in the task clone, plus the protected-path gate."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import os
import re
import signal
from collections import deque
from pathlib import Path

from agent_orchestrator.models import (
    Check,
    FindingIn,
    LogStream,
    Outcome,
    Project,
    Severity,
    StepResult,
    Task,
)
from agent_orchestrator.models.entities import DETAIL_MAX
from agent_orchestrator.runner.base import LineCallback
from agent_orchestrator.runner.claude import KILL_BIN, SH_BIN, build_env
from agent_orchestrator.workspace.workspace import Workspace

KILL_WAIT_S = 5.0
TAIL_LINES = 200
_TRACEBACK = re.compile(r'File "([^"]+)", line (\d+)')
_PATH_LINE = re.compile(r"^([^\s:\"'()]+\.\w+):(\d+):", re.MULTILINE)


def _inside(path: str, root: Path | None) -> str | None:
    """Path relative to the clone when it plausibly points into it, else None."""
    p = Path(path)
    if p.is_absolute():
        if root is None:
            return None
        try:
            return str(p.relative_to(root))
        except ValueError:
            return None
    if ".." in p.parts:
        return None
    if root is not None and not (root / p).exists():
        return None
    return str(p)


def extract_location(output: str, root: Path | None = None) -> tuple[str, int] | None:
    """Best effort: innermost traceback frame inside the clone, else the first `path:N:` line."""
    frames = [(f, int(n)) for f, n in _TRACEBACK.findall(output)]
    for f, n in reversed(frames):
        if (rel := _inside(f, root)) is not None:
            return rel, n
    for m in _PATH_LINE.finditer(output):
        if (rel := _inside(m.group(1), root)) is not None:
            return rel, int(m.group(2))
    return None


async def _kill_group(workspace: Workspace, pgid: int) -> None:
    """Kill the check's own process group, nothing broader."""
    run_as = workspace.config.run_as
    if run_as:
        with contextlib.suppress(OSError):
            killer = await asyncio.create_subprocess_exec(
                *run_as, KILL_BIN, "-KILL", "--", f"-{pgid}",
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


async def _run_check(
    workspace: Workspace, clone: Path, check: Check, on_line: LineCallback | None
) -> tuple[int | None, bool, str]:
    """-> (exit code or None, timed out, output tail)."""
    tail: deque[str] = deque(maxlen=TAIL_LINES)

    async def emit(stream: LogStream, text: str) -> None:
        if stream is not LogStream.system:
            tail.append(text)
        if on_line is not None:
            await on_line(stream, text)

    try:
        proc = await asyncio.create_subprocess_exec(
            *workspace.config.run_as, SH_BIN, "-c", check.command,
            cwd=clone, env=build_env({}), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as e:
        await emit(LogStream.system, f"не удалось запустить проверку {check.name}: {e}")
        return None, False, f"не удалось запустить: {e}"

    async def pump() -> None:
        async for raw in proc.stdout:
            await emit(LogStream.stdout, raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        await proc.wait()

    work = asyncio.ensure_future(pump())
    timed_out = False
    try:
        await asyncio.wait_for(asyncio.shield(work), timeout=check.timeout_s)
    except TimeoutError:
        timed_out = True
        await _kill_group(workspace, proc.pid)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(work), timeout=KILL_WAIT_S)
        work.cancel()
        await emit(LogStream.system, f"проверка {check.name}: таймаут {check.timeout_s}с, процессы убиты")
    except BaseException:
        await _kill_group(workspace, proc.pid)
        work.cancel()
        raise
    with contextlib.suppress(BaseException):
        await work
    return proc.returncode, timed_out, "\n".join(tail)[-DETAIL_MAX:]


async def run_checks(
    workspace: Workspace, project: Project, task: Task, checks: list[Check], on_line: LineCallback | None = None
) -> StepResult:
    clone = workspace.clone_path(project, task)
    findings: list[FindingIn] = []
    for check in checks:  # all of them run, so one report lists every failure
        code, timed_out, output = await _run_check(workspace, clone, check, on_line)
        if code == 0 and not timed_out:
            continue
        if timed_out:
            scenario = f"превышен таймаут {check.timeout_s}с"
        elif code is None:
            scenario = "проверка не запустилась"
        else:
            scenario = f"команда `{check.command}` завершилась с кодом {code}"
        loc = extract_location(output, clone)
        findings.append(FindingIn(
            severity=Severity.high, title=check.name, scenario=scenario, detail=output or None,
            file=loc[0] if loc else None, line=loc[1] if loc else None,
        ))
    for path in await workspace.changed_files(project, task):
        if any(fnmatch.fnmatch(path, pat) for pat in project.protected_paths):
            findings.append(FindingIn(
                severity=Severity.high, title=f"изменён защищённый путь {path}",
                scenario="задача не должна менять защищённые пути проекта", file=path,
            ))
    if findings:
        return StepResult(outcome=Outcome.fail, summary=f"проверки не пройдены: {len(findings)}", findings=findings)
    return StepResult(outcome=Outcome.ok, summary=f"все проверки пройдены ({len(checks)})")
