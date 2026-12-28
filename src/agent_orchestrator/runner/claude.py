"""Claude Code runner: the single place the service launches `claude`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
from collections import deque
from pathlib import Path

from agent_orchestrator.models import Config, LogStream, Role
from agent_orchestrator.runner.base import EventCallback, LineCallback, RunRequest, RunResult
from agent_orchestrator.runner.lines import read_lines
from agent_orchestrator.sandbox.base import Profile, Sandbox, SandboxError, SandboxSpec, sandbox_failure
from agent_orchestrator.sandbox.bwrap import HOME

# Read-only roles (reviewer, security) get an allowlist of built-in tools, whatever their configuration says,
# and the write tools are denied explicitly as well.
READ_ONLY_TOOLS = ("Read", "Grep", "Glob")
WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash")
KILL_GRACE_S = 5.0
CLAUDE_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
MAX_LINE = 64 * 1024 * 1024  # a single stream-json line (e.g. a big tool result) can be large
RAW_LINE_MAX = 4000  # a line that is not stream-json, shown as it is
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


def find_claude(name: str) -> Path | None:
    """The real path of `claude`, looked up for every run: its updates replace the file. A desktop session may
    lack ~/.local/bin in PATH, so the native installer's place is tried as well."""
    found = shutil.which(name)
    if found is None and name == "claude":
        found = shutil.which(str(Path.home() / ".local/bin/claude"))
    return Path(found).resolve() if found else None


def build_argv(claude: str, request: RunRequest) -> list[str]:
    """The prompt is not in argv: it goes through stdin (argv size limit, /proc visibility)."""
    snap = request.snapshot
    argv = [
        claude, "-p",
        "--output-format", "stream-json", "--verbose",
        "--model", snap.model,
        "--setting-sources", "user",
        "--strict-mcp-config",  # no servers from a .mcp.json the dev agent may have written
        "--no-session-persistence",
        "--append-system-prompt", snap.prompt,
        *build_tool_args(request),
    ]
    if request.json_schema is not None:
        argv += ["--json-schema", json.dumps(request.json_schema)]
    return argv


def build_env(token: str | None, extra: dict[str, str]) -> dict[str, str]:
    """Added to the sandbox's own allowlist; the author's settings, hooks and plugins stay outside."""
    env = {"CLAUDE_CONFIG_DIR": f"{HOME}/.claude", "DISABLE_AUTOUPDATER": "1", **extra}
    if token:
        env[CLAUDE_TOKEN] = token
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
        return _short(line, RAW_LINE_MAX)
    if not isinstance(d, dict):
        return _short(line, RAW_LINE_MAX)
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
    return _short(line, RAW_LINE_MAX)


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
    def __init__(self, config: Config, sandbox: Sandbox, kill_grace_s: float = KILL_GRACE_S) -> None:
        self._config = config
        self._sandbox = sandbox
        self._grace = kill_grace_s

    async def run(
        self, request: RunRequest, on_line: LineCallback, on_event: EventCallback | None = None
    ) -> RunResult:
        # on_event is accepted but not called yet: the event parser arrives with the history stream
        claude = await asyncio.to_thread(find_claude, self._config.claude_bin)
        if claude is None:
            return RunResult(exit_code=None, error=f"не найден claude: {self._config.claude_bin}")
        token = self._config.claude_token()
        spec = SandboxSpec(
            profile=Profile.review if request.snapshot.role.read_only else Profile.dev,
            clone=request.cwd, argv=build_argv(str(claude), request), env=build_env(token, request.extra_env),
            ro_paths=[claude, *request.ro_paths],
        )
        pipe = asyncio.subprocess.PIPE
        try:
            process = await self._sandbox.start(spec, stdin=pipe, stdout=pipe, stderr=pipe, limit=2**20)
        except SandboxError as e:
            return RunResult(exit_code=None, error=str(e))
        proc = process.proc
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
            async for line in read_lines(stream, MAX_LINE):
                if kind is LogStream.stdout:
                    parser.feed(line)
                    text = render_line(line)
                else:
                    stderr_tail.append(line)
                    text = line
                if text is not None:
                    await on_line(kind, text)

        work = asyncio.gather(
            feed_stdin(), pump(proc.stdout, LogStream.stdout), pump(proc.stderr, LogStream.stderr), proc.wait()
        )
        problems: list[str] = []
        try:
            done, _ = await asyncio.wait({work}, timeout=request.snapshot.timeout_s)
            timed_out = not done
            if timed_out:
                problems = await process.terminate(self._grace)
                await asyncio.wait({work}, timeout=5)
                for msg in problems:
                    with contextlib.suppress(Exception):  # a failing log store must not hide the kill result
                        await on_line(LogStream.system, msg)
            else:
                await process.close()  # leftovers of the agent
                work.result()  # raises what a callback raised
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await process.terminate(self._grace)
            raise
        finally:
            work.cancel()
            await process.close()

        exit_code = proc.returncode
        error: str | None = None
        if (failure := sandbox_failure(process)) is not None:
            error = failure
        elif timed_out:
            error = f"timed out after {request.snapshot.timeout_s}s"
        elif exit_code != 0:
            tail = "\n".join(stderr_tail)
            error = f"exit code {exit_code}" + (f": {tail}" if tail else "")
        elif parser.is_error:
            error = f"claude reported an error: {parser.result_text}"
        elif not parser.seen_result:
            error = "claude exited without a result line"
        if error is not None and not timed_out and not token:
            error += f" ({CLAUDE_TOKEN} не задан: создайте токен командой `claude setup-token`)"
        if problems:
            error = "; ".join(filter(None, [error, *problems]))
        return RunResult(
            exit_code=exit_code, result_text=parser.result_text, structured=parser.structured,
            cost_usd=parser.cost_usd, timed_out=timed_out, error=error,
        )
