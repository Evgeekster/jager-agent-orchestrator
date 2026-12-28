"""Project checks: shell commands run in the sandbox on the task clone, plus the protected-path gate."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import re
import time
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
from agent_orchestrator.runner.lines import CUT_MARK, read_lines
from agent_orchestrator.sandbox.base import Profile, SandboxError, SandboxSpec, sandbox_failure, without_noise
from agent_orchestrator.workspace.workspace import Workspace
from agent_orchestrator.workspace.worktree import is_plain_path

BUDGET_S = 1800.0  # for all checks of a project together
KILL_WAIT_S = 5.0
MAX_LINE = 256 * 1024
TAIL_LINES = 200
LINE_MAX = 2**31 - 1
PROTECTED_MAX = 20  # findings listed one by one; the rest is a number
_TRACEBACK = re.compile(r'File "([^"]+)", line (\d{1,10})\b')
_PATH_LINE = re.compile(r"^([^\s:\"'()]+\.\w+):(\d{1,10}):", re.MULTILINE)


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
    if root is not None and not is_plain_path(root, str(p)):  # never look through an agent's symlink
        return None
    return str(p)


def extract_location(output: str, root: Path | None = None) -> tuple[str, int] | None:
    """Best effort: innermost traceback frame inside the clone, else the first `path:N:` line."""
    frames = [(f, int(n)) for f, n in _TRACEBACK.findall(output)]
    for f, n in reversed(frames):
        if 1 <= n <= LINE_MAX and (rel := _inside(f, root)) is not None:
            return rel, n
    for m in _PATH_LINE.finditer(output):
        if 1 <= int(m.group(2)) <= LINE_MAX and (rel := _inside(m.group(1), root)) is not None:
            return rel, int(m.group(2))
    return None


def is_protected(path: str, patterns: list[str]) -> bool:
    """`dir/` protects everything below it; other patterns are fnmatch globs."""
    return any(path.startswith(p) if p.endswith("/") else fnmatch.fnmatch(path, p) for p in patterns)


async def _run_check(
    workspace: Workspace, clone: Path, project: Project, check: Check, on_line: LineCallback | None, timeout_s: float
) -> tuple[int, bool, str]:
    """-> (exit code, timed out, output tail). Raises SandboxError: then the check says nothing about the code."""
    tail: deque[str] = deque(maxlen=TAIL_LINES)

    hide = workspace.redactor.line_filter()

    async def emit(stream: LogStream, text: str) -> None:
        text = hide(text)  # before the tail is cut
        if stream is not LogStream.system:
            tail.append(text)
        if on_line is not None:
            await on_line(stream, text)

    spec = SandboxSpec(
        profile=Profile.checks, clone=clone, argv=["/bin/sh", "-c", check.command],
        ro_paths=[Path(p) for p in project.sandbox_ro_paths],
    )
    process = await workspace.sandbox.start(
        spec, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        limit=2**16,
    )
    proc = process.proc

    async def pump() -> None:
        async for line, cut in read_lines(proc.stdout, MAX_LINE):  # type: ignore[arg-type]
            clean = without_noise(line)
            if clean or not line:
                await emit(LogStream.stdout, clean + CUT_MARK if cut else clean)

    work = asyncio.gather(pump(), proc.wait())
    try:
        done, _ = await asyncio.wait({work}, timeout=timeout_s)
        timed_out = not done
        await process.close()  # whatever the check left running; the end of its output follows
        if timed_out:
            await asyncio.wait({work}, timeout=KILL_WAIT_S)
        if work.done():
            work.result()  # a failing log store must not pass for a finished check
    finally:
        work.cancel()
        await process.close()
    if (failure := sandbox_failure(process)) is not None:
        raise SandboxError(failure)
    if timed_out:
        await emit(LogStream.system, f"проверка {check.name}: таймаут {timeout_s:.0f}с, процессы убиты")
    return proc.returncode, timed_out, "\n".join(tail)[-DETAIL_MAX:]  # type: ignore[return-value]


async def run_checks(
    workspace: Workspace, project: Project, task: Task, checks: list[Check], on_line: LineCallback | None = None,
    head: str | None = None, budget_s: float = BUDGET_S,
) -> StepResult:
    """`head`: the commit under check. The protected-path gate then looks at the commit, not at the working
    tree, which a check command could have put back in order."""
    clone = workspace.clone_path(project, task)
    findings: list[FindingIn] = []
    end = time.monotonic() + budget_s
    for i, check in enumerate(checks):  # all of them run, so one report lists every failure
        left = end - time.monotonic()
        try:
            code, timed_out, output = await _run_check(
                workspace, clone, project, check, on_line, max(0.0, min(left, check.timeout_s)))
        except SandboxError as e:
            return StepResult(outcome=Outcome.crash, error=f"проверка {check.name}: {e}")
        if code == 0 and not timed_out:
            continue
        if timed_out and left < check.timeout_s:
            skipped = ", ".join(c.name for c in checks[i + 1:])
            findings.append(FindingIn(
                severity=Severity.high, title=f"проверки не уложились в общее время: {check.name}",
                scenario=f"на все проверки вместе отведено {budget_s:g} с, проверка {check.name} остановлена на {left:.0f} с работы"
                + (f"; не запускались: {skipped}" if skipped else ""), detail=output or None,
            ))
            break
        if timed_out:
            scenario = f"превышен таймаут {check.timeout_s}с"
        else:
            scenario = f"команда `{check.command}` завершилась с кодом {code}"
        loc = extract_location(output, clone)
        findings.append(FindingIn(
            severity=Severity.high, title=check.name, scenario=scenario, detail=output or None,
            file=loc[0] if loc else None, line=loc[1] if loc else None,
        ))
    await workspace.drop_special(clone)  # git may read .gitattributes even to compare two commits
    changed = await workspace.changed_files(project, task, head)
    protected = [path for path in changed if is_protected(path, project.protected_paths)]
    for path in protected[:PROTECTED_MAX]:
        findings.append(FindingIn(
            severity=Severity.high, title=f"изменён защищённый путь {path}",
            scenario="задача не должна менять защищённые пути проекта", file=path,
        ))
    if (more := len(protected) - PROTECTED_MAX) > 0:
        findings.append(FindingIn(
            severity=Severity.high, title=f"изменены и другие защищённые пути: ещё {more}",
            scenario="задача не должна менять защищённые пути проекта",
        ))
    if findings:
        return StepResult(outcome=Outcome.fail, summary=f"проверки не пройдены: {len(findings)}", findings=findings)
    return StepResult(outcome=Outcome.ok, summary=f"все проверки пройдены ({len(checks)})")
