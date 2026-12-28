"""Claude Code runner: the single place the service launches `claude`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from collections import deque

from agent_orchestrator.models import Config, LogStream, Role
from agent_orchestrator.runner.base import LineCallback, RunRequest, RunResult

# Never available to read-only roles (reviewer, security), whatever their configuration says.
WRITE_TOOLS = ("Edit", "Write", "NotebookEdit", "Bash")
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
    if request.snapshot.role.read_only:
        allowed = [t for t in allowed if _tool_name(t) not in WRITE_TOOLS]
        disallowed += [t for t in WRITE_TOOLS if t not in disallowed]
    args: list[str] = []
    # One comma-joined value: the flags are variadic and would otherwise swallow later arguments.
    if allowed:
        args += ["--allowed-tools", ",".join(allowed)]
    if disallowed:
        args += ["--disallowed-tools", ",".join(disallowed)]
    return args


def build_argv(config: Config, request: RunRequest) -> list[str]:
    snap = request.snapshot
    argv = [
        *config.run_as, config.claude_bin, "-p", request.prompt,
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
    def __init__(self, config: Config) -> None:
        self._config = config

    async def run(self, request: RunRequest, on_line: LineCallback) -> RunResult:
        argv = build_argv(self._config, request)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=request.cwd,
            env=build_env(request.extra_env),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=STREAM_LIMIT,
        )
        parser = StreamParser()
        stderr_tail: deque[str] = deque(maxlen=STDERR_TAIL)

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
            await asyncio.gather(pump(proc.stdout, LogStream.stdout), pump(proc.stderr, LogStream.stderr))
            return await proc.wait()

        task = asyncio.ensure_future(drive())
        timed_out = False
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=request.snapshot.timeout_s)
        except TimeoutError:
            timed_out = True
        except BaseException:
            self._kill(proc)
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            raise
        if timed_out:
            self._kill(proc)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(task, timeout=5)
            task.cancel()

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
        return RunResult(
            exit_code=exit_code, result_text=parser.result_text, structured=parser.structured,
            cost_usd=parser.cost_usd, timed_out=timed_out, error=error,
        )

    @staticmethod
    def _kill(proc: asyncio.subprocess.Process) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
