"""Claude Code runner: the single place the service launches `claude`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from collections import deque

from agent_orchestrator.models import Config, LogStream, Role
from agent_orchestrator.runner.base import EventCallback, LineCallback, RunRequest, RunResult

# Read-only roles (reviewer, security) get an allowlist of built-in tools, whatever their configuration says,
# and the write tools are denied explicitly as well.
# Programs the service runs as the agent user; absolute paths, the sudoers rule lists exactly these.
SH_BIN = "/bin/sh"
ENV_BIN = "/usr/bin/env"
KILL_BIN = "/bin/kill"
MKDIR_BIN = "/bin/mkdir"
RM_BIN = "/bin/rm"
CHMOD_BIN = "/bin/chmod"

READ_ONLY_TOOLS = ("Read", "Grep", "Glob")
WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash")
KILL_GRACE_S = 5.0
SECRET_ENV = ("AO_GITHUB_TOKEN", "AO_TELEGRAM_TOKEN")
STREAM_LIMIT = 64 * 1024 * 1024  # a single stream-json line (e.g. a big tool result) can be large
TOOL_RESULT_MAX = 500
TOOL_INPUT_MAX = 150
TEXT_MAX = 1000
STDERR_TAIL = 20


def _tool_name(spec: str) -> str:
    return spec.split("(", 1)[0].strip()


def build_tool_args(request: RunRequest) -> list[str]:
    allowed = list(request.snapshot.allowed_tools)
    disallowed = list(request.snapshot.disallowed_tools)
    args: list[str] = []
    if request.snapshot.role.read_only:
        allowed = [t for t in allowed if _tool_name(t) in READ_ONLY_TOOLS]
        disallowed += [t for t in WRITE_TOOLS if t not in disallowed]
        args += ["--tools", ",".join(READ_ONLY_TOOLS)]
    # One comma-joined value: the flags are variadic and would otherwise swallow later arguments.
    if allowed:
        args += ["--allowed-tools", ",".join(allowed)]
    if disallowed:
        args += ["--disallowed-tools", ",".join(disallowed)]
    return args


def build_argv(config: Config, request: RunRequest) -> list[str]:
    """The prompt is not in argv: it goes through stdin (argv size limit, /proc visibility)."""
    snap = request.snapshot
    # sudo's env_reset drops our environment, so under run_as the extra variables travel via `env`.
    env_prefix = [ENV_BIN, *(f"{k}={v}" for k, v in request.extra_env.items())] if config.run_as and request.extra_env else []
    argv = [
        *config.run_as, *env_prefix, config.claude_bin, "-p",
        "--output-format", "stream-json", "--verbose",
        "--model", snap.model,
        "--setting-sources", "user",
        "--no-session-persistence",
        "--append-system-prompt", snap.prompt,
        *build_tool_args(request),
    ]
    if request.json_schema is not None:
        argv += ["--json-schema", json.dumps(request.json_schema)]
    return argv


def build_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    env.update(extra)
    return env


def _short(value: object, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "..."


def _tool_result_text(content: object) -> str:
    if isinstance(content, list):
        return "\n".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in content)
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


def render_line(line: str) -> str | None:
    """Short human-readable text for one stdout line; None to drop it; unknown lines verbatim."""
    try:
        d = json.loads(line)
    except json.JSONDecodeError:
        return line
    if not isinstance(d, dict):
        return line
    kind, sub = d.get("type"), d.get("subtype")
    if kind == "system":
        if sub in ("hook_started", "hook_response"):
            return f"hook: {d.get('hook_name', '?')}" + (" (started)" if sub == "hook_started" else "")
        if sub == "init":
            return f"session started (model {d.get('model', '?')})"
        if sub == "thinking_tokens":
            return None
    elif kind == "rate_limit_event":
        return None
    elif kind == "assistant":
        parts = []
        for block in d.get("message", {}).get("content", []):
            if block.get("type") == "text":
                parts.append(_short(block.get("text", ""), TEXT_MAX))
            elif block.get("type") == "tool_use":
                parts.append(f"[{block.get('name')}] {_short(block.get('input', {}), TOOL_INPUT_MAX)}")
        return "\n".join(parts) if parts else None
    elif kind == "user":
        parts = []
        for block in d.get("message", {}).get("content", []):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                parts.append("result: " + _tool_result_text(block.get("content"))[:TOOL_RESULT_MAX])
        return "\n".join(parts) if parts else None
    elif kind == "result":
        return f"result: {_short(d.get('result', ''), TEXT_MAX)}"
    return line


class StreamParser:
    """Collects the final `result` line of a stream-json run."""

    def __init__(self) -> None:
        self.result_text = ""
        self.cost_usd = 0.0
        self.structured: dict | None = None
        self.is_error = False
        self.seen_result = False

    def feed(self, line: str) -> None:
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(d, dict) or d.get("type") != "result":
            return
        self.seen_result = True
        self.result_text = d.get("result") or ""
        self.cost_usd = float(d.get("total_cost_usd") or 0.0)
        self.is_error = bool(d.get("is_error"))
        structured = d.get("structured_output")
        self.structured = structured if isinstance(structured, dict) else None


class ClaudeCodeRunner:
    def __init__(self, config: Config, kill_grace_s: float = KILL_GRACE_S) -> None:
        self._config = config
        self._grace = kill_grace_s

    async def run(
        self, request: RunRequest, on_line: LineCallback, on_event: EventCallback | None = None
    ) -> RunResult:
        # on_event is accepted but not called yet: the event parser arrives with the history stream
        argv = build_argv(self._config, request)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=request.cwd,
                env=build_env(request.extra_env),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=STREAM_LIMIT,
            )
        except OSError as e:
            return RunResult(exit_code=None, error=f"failed to start {argv[0]}: {e}")
        parser = StreamParser()
        stderr_tail: deque[str] = deque(maxlen=STDERR_TAIL)

        async def feed_stdin() -> None:
            try:
                proc.stdin.write(request.prompt.encode())
                await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass  # the child exited without reading its prompt; its exit status says why

        async def pump(stream: asyncio.StreamReader, kind: LogStream) -> None:
            async for raw in stream:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if kind is LogStream.stdout:
                    parser.feed(line)
                    text = render_line(line)
                else:
                    stderr_tail.append(line)
                    text = line
                if text is not None:
                    await on_line(kind, text)

        async def drive() -> int:
            await asyncio.gather(feed_stdin(), pump(proc.stdout, LogStream.stdout), pump(proc.stderr, LogStream.stderr))
            return await proc.wait()

        task = asyncio.ensure_future(drive())
        timed_out = False
        problems: list[str] = []
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=request.snapshot.timeout_s)
        except TimeoutError:
            timed_out = True
        except BaseException:
            with contextlib.suppress(Exception):
                await self._terminate(proc, on_line)
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            raise
        if timed_out:
            problems = await self._terminate(proc, on_line)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(task, timeout=5)
            task.cancel()
        else:
            await kill_group(self._config.run_as, proc.pid)  # leftovers the agent left in its group

        exit_code = proc.returncode
        error: str | None = None
        if timed_out:
            error = f"timed out after {request.snapshot.timeout_s}s"
        elif exit_code != 0:
            tail = "\n".join(stderr_tail)
            error = f"exit code {exit_code}" + (f": {tail}" if tail else "")
        elif parser.is_error:
            error = f"claude reported an error: {parser.result_text}"
        elif not parser.seen_result:
            error = "claude exited without a result line"
        if problems:
            error = "; ".join(filter(None, [error, *problems]))
        return RunResult(
            exit_code=exit_code, result_text=parser.result_text, structured=parser.structured,
            cost_usd=parser.cost_usd, timed_out=timed_out, error=error,
        )

    async def _terminate(self, proc: asyncio.subprocess.Process, on_line: LineCallback) -> list[str]:
        """SIGTERM, grace, then KILL the whole group even if the leader already exited (members that
        ignore SIGTERM outlive it); every signal is scoped to the child's own process group."""
        pgid = proc.pid  # start_new_session=True makes the child its own group leader
        problems: list[str] = []
        try:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except PermissionError as e:
                problems.append(f"SIGTERM to process group {pgid} failed: {e}")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=self._grace)
        finally:
            problems += await kill_group(self._config.run_as, pgid)
        for msg in problems:
            with contextlib.suppress(Exception):  # a failing log store must not hide the kill result
                await on_line(LogStream.system, msg)
        return problems


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # members run as another user (run_as)
    return True


async def kill_group(run_as: list[str], pgid: int) -> list[str]:
    """SIGKILL process group `pgid` as the agent (run_as `kill`) and as ourselves; never anything broader.
    Returns problems, but only for a group that existed when we started (an empty group is the normal case)."""
    existed = _group_exists(pgid)
    problems: list[str] = []
    if run_as:
        cmd = [*run_as, KILL_BIN, "-KILL", "--", f"-{pgid}"]
        try:
            killer = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, err = await killer.communicate()
            if killer.returncode != 0:
                detail = err.decode(errors="replace").strip()
                problems.append(f"{' '.join(cmd)} failed with exit code {killer.returncode}: {detail}")
        except OSError as e:
            problems.append(f"{' '.join(cmd)} could not run: {e}")
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError as e:
        problems.append(f"SIGKILL to process group {pgid} failed: {e}")
    return problems if existed else []
