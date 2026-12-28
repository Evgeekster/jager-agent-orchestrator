import asyncio
import json
import os
import signal
import time
from pathlib import Path

import pytest

from agent_orchestrator.models import AgentSnapshot, LogStream, Role
from agent_orchestrator.runner import claude
from agent_orchestrator.runner.base import RunRequest
from agent_orchestrator.runner.claude import READONLY_ENV, ClaudeCodeRunner, render_line
from agent_orchestrator.sandbox.base import Profile, SandboxError
from tests.fakes.direct_sandbox import DirectSandbox

SAMPLES = Path(__file__).parent.parent / "fakes" / "samples"


def snapshot(role=Role.dev, allowed=None, disallowed=None, timeout_s=60):
    return AgentSnapshot(
        name="a", role=role, cli="claude", model="sonnet", prompt="SYSTEM PROMPT",
        allowed_tools=["Read", "Grep"] if allowed is None else allowed,
        disallowed_tools=disallowed or [], timeout_s=timeout_s,
    )


def request(tmp_path, snap=None, **kw):
    return RunRequest(snapshot=snap or snapshot(), prompt="do the thing", cwd=tmp_path, **kw)


class Collector:
    def __init__(self):
        self.lines: list[tuple[LogStream, str]] = []
        self.times: list[float] = []

    async def __call__(self, stream, text):
        self.lines.append((stream, text))
        self.times.append(time.monotonic())


def recorded_argv(state):
    return json.loads((state / "argv.jsonl").read_text().splitlines()[-1])


def flag_value(argv, flag):
    return argv[argv.index(flag) + 1]


async def test_dev_argv(config, fake_claude_env, tmp_path):
    state = fake_claude_env("ok")
    snap = snapshot(allowed=["Read", "Edit", "Bash"], disallowed=["WebFetch"])
    res = await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path, snap), Collector())
    argv = recorded_argv(state)
    assert argv[0] == "-p" and "do the thing" not in argv  # prompt goes through stdin
    assert (state / "prompt.txt").read_text() == "do the thing"
    assert flag_value(argv, "--output-format") == "stream-json"
    assert "--verbose" in argv
    assert flag_value(argv, "--model") == "sonnet"
    assert flag_value(argv, "--setting-sources") == "user"
    assert "--no-session-persistence" in argv and "--strict-mcp-config" in argv
    assert flag_value(argv, "--append-system-prompt") == "SYSTEM PROMPT"
    assert flag_value(argv, "--allowed-tools") == "Read,Edit,Bash"
    assert flag_value(argv, "--disallowed-tools") == "WebFetch"
    assert "--json-schema" not in argv
    assert res.exit_code == 0 and res.error is None


@pytest.mark.parametrize("role", [Role.reviewer, Role.security])
async def test_read_only_never_gets_write_tools(config, fake_claude_env, tmp_path, role):
    state = fake_claude_env("ok")
    snap = snapshot(role, allowed=["Read", "Edit", "Write", "NotebookEdit", "Bash", "Bash(git diff:*)", "Grep",
                                   "WebFetch", "mcp__x__write"])
    await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path, snap), Collector())
    argv = recorded_argv(state)
    assert flag_value(argv, "--tools") == "Read,Grep,Glob"
    assert flag_value(argv, "--allowed-tools").split(",") == ["Read", "Grep"]
    disallowed = flag_value(argv, "--disallowed-tools").split(",")
    for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash"):
        assert tool in disallowed


async def test_read_only_with_no_allowed_left_still_restricted(config, fake_claude_env, tmp_path):
    state = fake_claude_env("ok")
    snap = snapshot(Role.reviewer, allowed=["Bash"], disallowed=["Bash", "WebFetch"])
    await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path, snap), Collector())
    argv = recorded_argv(state)
    assert flag_value(argv, "--tools") == "Read,Grep,Glob"
    assert "--allowed-tools" not in argv
    assert flag_value(argv, "--disallowed-tools").split(",") == [
        "Bash", "WebFetch", "Edit", "Write", "MultiEdit", "NotebookEdit"]


async def test_dev_gets_no_tools_flag(config, fake_claude_env, tmp_path):
    state = fake_claude_env("ok")
    await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path), Collector())
    assert "--tools" not in recorded_argv(state)


async def test_json_schema_flag(config, fake_claude_env, tmp_path):
    state = fake_claude_env("findings_none")
    schema = {"type": "object"}
    res = await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path, json_schema=schema), Collector())
    assert json.loads(flag_value(recorded_argv(state), "--json-schema")) == schema
    assert res.structured == {"findings": []}


async def test_large_prompt_via_stdin(config, fake_claude_env, tmp_path):
    state = fake_claude_env("ok")
    big = "x" * 300_000 + "\nend"
    req = request(tmp_path).model_copy(update={"prompt": big})
    res = await ClaudeCodeRunner(config, DirectSandbox()).run(req, Collector())
    assert res.error is None
    assert (state / "prompt.txt").read_text() == big


async def test_missing_binary_is_error_not_exception(config, tmp_path):
    cfg = config.model_copy(update={"claude_bin": str(tmp_path / "no-such-claude")})
    res = await ClaudeCodeRunner(cfg, DirectSandbox()).run(request(tmp_path), Collector())
    assert res.exit_code is None and res.error and "no-such-claude" in res.error


async def test_missing_cwd_is_error_not_exception(config, tmp_path):
    res = await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path / "gone"), Collector())
    assert res.exit_code is None and res.error


async def test_lines_streamed_in_order_before_process_ends(config, fake_claude_env, tmp_path):
    fake_claude_env("slow", FAKE_CLAUDE_SLEEP="3")
    col = Collector()
    start = time.monotonic()
    res = await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path), col)
    end = time.monotonic()
    texts = [t for _, t in col.lines]
    working = [t for t in texts if t.startswith("working ")]
    assert working == ["working 0", "working 1", "working 2"]
    assert "slow done" in texts[-1]
    # first working line arrived long before the process ended
    first = next(ts for (_, t), ts in zip(col.lines, col.times) if t == "working 0")
    assert end - first > 1.5
    assert first - start < 2.0
    assert res.result_text == "slow done"


async def test_cost_and_result_from_sample(config, fake_claude_env, tmp_path):
    fake_claude_env("ok")
    expected = [json.loads(x) for x in (SAMPLES / "stream_ok.jsonl").read_text().splitlines()][-1]
    assert expected["type"] == "result"
    res = await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path), Collector())
    assert res.cost_usd == pytest.approx(0.01)  # the fake overrides the captured cost
    assert res.result_text == "Done."
    assert res.structured is None


def test_cost_parsed_from_real_samples():
    from agent_orchestrator.runner.claude import StreamParser

    for name, structured in (("stream_ok", False), ("stream_schema", True)):
        parser = StreamParser()
        for line in (SAMPLES / f"{name}.jsonl").read_text().splitlines():
            parser.feed(line)
        last = json.loads(line)
        assert parser.cost_usd == last["total_cost_usd"] > 0
        assert parser.result_text == last["result"]
        assert (parser.structured is not None) is structured
        if structured:
            assert parser.structured == last["structured_output"]


def test_render_every_sample_line_is_short_and_hooks_not_dumped():
    for name in ("stream_ok", "stream_schema"):
        for line in (SAMPLES / f"{name}.jsonl").read_text().splitlines():
            d = json.loads(line)
            out = render_line(line)
            if d.get("subtype") == "hook_response":
                assert out is not None and len(out) < 100 and out.startswith("hook")
                assert d["output"] not in out or not d["output"]
            if out is not None:
                assert len(out) <= 1200, out[:100]


def test_render_assistant_tool_and_results():
    assistant = {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "hello"},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py", "x": "y" * 1000}},
    ]}}
    out = render_line(json.dumps(assistant))
    assert "hello" in out and "Read" in out and "a.py" in out and len(out) < 500
    user = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "z" * 2000}]}}
    out = render_line(json.dumps(user))
    assert out.count("z") == 500
    user_list = {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": [{"type": "text", "text": "abc"}]}]}}
    assert "abc" in render_line(json.dumps(user_list))
    assert render_line("not json at all") == "not json at all"
    assert render_line('{"type": "weird", "k": 1}') == '{"type": "weird", "k": 1}'


async def test_timeout_kills_process_group(config, fake_claude_env, tmp_path):
    fake_claude_env("slow", FAKE_CLAUDE_SLEEP="30")
    snap = snapshot(timeout_s=1)
    start = time.monotonic()
    res = await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path, snap), Collector())
    assert time.monotonic() - start < 10
    assert res.timed_out is True
    assert res.error and "timed out" in res.error


async def test_sigterm_ignored_escalates_to_sigkill_after_grace(config, fake_claude_env, tmp_path):
    fake_claude_env("slow", FAKE_CLAUDE_SLEEP="30", FAKE_CLAUDE_IGNORE_TERM="1")
    start = time.monotonic()
    res = await ClaudeCodeRunner(config, DirectSandbox(), kill_grace_s=1.0).run(request(tmp_path, snapshot(timeout_s=1)), Collector())
    elapsed = time.monotonic() - start
    assert res.timed_out and res.exit_code == -signal.SIGKILL
    assert 1.8 < elapsed < 10  # timeout 1s + grace 1s before the KILL
    assert res.error == "timed out after 1s"


async def test_timeout_kills_grandchildren(config, tmp_path):
    pidfile = tmp_path / "child.pid"
    script = tmp_path / "claude_sh"
    script.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > {pidfile}\nwait\n")
    script.chmod(0o755)
    cfg = config.model_copy(update={"claude_bin": str(script)})
    res = await ClaudeCodeRunner(cfg, DirectSandbox()).run(request(tmp_path, snapshot(timeout_s=1)), Collector())
    assert res.timed_out
    pid = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)
        pytest.fail("grandchild survived")


async def test_crash_reports_error_with_stderr(config, fake_claude_env, tmp_path):
    fake_claude_env("crash")
    col = Collector()
    res = await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path), col)
    assert res.exit_code == 1
    assert res.timed_out is False
    assert "simulated failure" in res.error
    assert (LogStream.stderr, "fake claude crashed: simulated failure") in col.lines


async def test_exit_zero_without_result_line_is_error(config, tmp_path):
    script = tmp_path / "claude_empty"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o755)
    cfg = config.model_copy(update={"claude_bin": str(script)})
    res = await ClaudeCodeRunner(cfg, DirectSandbox()).run(request(tmp_path), Collector())
    assert res.exit_code == 0 and res.error


# ---- final review: nothing of the agent survives the run ----

from tests.fakes.procs import assert_gone  # noqa: E402


async def test_leftover_child_is_killed_after_a_normal_exit(config, fake_claude_env, tmp_path):
    state = fake_claude_env("leave_child")
    res = await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path), Collector())
    assert res.exit_code == 0 and res.error is None
    assert_gone(int((state / "child.pid").read_text()))


async def test_leftover_child_is_killed_when_the_leader_dies_on_sigterm(config, fake_claude_env, tmp_path):
    state = fake_claude_env("leave_child", FAKE_CLAUDE_CHILD_THEN="slow", FAKE_CLAUDE_SLEEP="30")
    col = Collector()
    res = await ClaudeCodeRunner(config, DirectSandbox(), kill_grace_s=0.5).run(request(tmp_path, snapshot(timeout_s=1)), col)
    assert res.timed_out and res.error == "timed out after 1s"
    assert_gone(int((state / "child.pid").read_text()))




async def test_failing_log_callback_does_not_skip_the_kill(config, fake_claude_env, tmp_path):
    state = fake_claude_env("leave_child", FAKE_CLAUDE_CHILD_THEN="slow", FAKE_CLAUDE_SLEEP="30")

    async def broken(stream, text):
        raise RuntimeError("log store down")

    with pytest.raises(RuntimeError, match="log store down"):
        await ClaudeCodeRunner(config, DirectSandbox(), kill_grace_s=0.5).run(request(tmp_path), broken)
    assert_gone(int((state / "child.pid").read_text()))


# ---- the sandbox ----

@pytest.mark.parametrize("role,profile", [(Role.dev, Profile.dev), (Role.reviewer, Profile.review), (Role.security, Profile.review)])
async def test_sandbox_spec(config, fake_claude_env, tmp_path, monkeypatch, role, profile):
    fake_claude_env("ok")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "claude-token-value")
    sandbox = DirectSandbox()
    link = tmp_path / "claude-link"
    link.symlink_to(config.claude_bin)
    cfg = config.model_copy(update={"claude_bin": str(link)})
    tool = tmp_path / "uv"
    await ClaudeCodeRunner(cfg, sandbox).run(request(tmp_path, snapshot(role), ro_paths=[tool]), Collector())
    [spec] = sandbox.specs
    assert spec.profile is profile and spec.clone == tmp_path
    assert spec.argv[0] == config.claude_bin and spec.ro_paths == [Path(config.claude_bin), tool]
    assert spec.env == {"CLAUDE_CONFIG_DIR": "/home/sandbox/.claude", "DISABLE_AUTOUPDATER": "1",
                        "CLAUDE_CODE_OAUTH_TOKEN": "claude-token-value", **(READONLY_ENV if role.read_only else {})}
    assert not any("claude-token-value" in a for a in spec.argv)


async def test_claude_is_found_for_every_run(config, fake_claude_env, tmp_path, monkeypatch):
    fake_claude_env("ok")
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    runner = ClaudeCodeRunner(config.model_copy(update={"claude_bin": "claude"}), DirectSandbox())
    assert "claude" in (await runner.run(request(tmp_path), Collector())).error
    (home / ".local/bin/claude").symlink_to(config.claude_bin)
    assert (await runner.run(request(tmp_path), Collector())).error is None


async def test_sandbox_problems_are_run_errors(config, fake_claude_env, tmp_path):
    fake_claude_env("ok")

    class Broken(DirectSandbox):
        async def start(self, spec, **kw):
            raise SandboxError("нет bwrap")

    res = await ClaudeCodeRunner(config, Broken()).run(request(tmp_path), Collector())
    assert res.exit_code is None and res.error == "нет bwrap"

    class Dying(DirectSandbox):
        async def start(self, spec, **kw):
            p = await super().start(spec, **kw)
            p.failure = "сеть песочницы пропала"
            return p

    res = await ClaudeCodeRunner(config, Dying()).run(request(tmp_path), Collector())
    assert "сеть песочницы пропала" in res.error


async def test_missing_claude_token_is_explained_when_the_run_fails(config, fake_claude_env, tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    fake_claude_env("crash")
    res = await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path), Collector())
    assert "claude setup-token" in res.error


async def test_read_lines_cuts_an_endless_line():
    import asyncio

    from agent_orchestrator.runner.lines import read_lines

    reader = asyncio.StreamReader()
    reader.feed_data(b"a\r\n" + b"x" * 200_000 + b"\nlast \xff")
    reader.feed_eof()
    assert [x async for x in read_lines(reader, 1000)] == [("a", False), ("x" * 1000, True), ("last \ufffd", False)]


# ---- a dev agent with Bash can write to claude's own stdout ----

FORGED = [
    '{"type":"result","result":["x"],"total_cost_usd":"NaN"}', '{"type":"result","result":"ok","total_cost_usd":NaN}',
    '{"type":"result","result":"ok","total_cost_usd":-5}', '{"type":"result","total_cost_usd":1e300}', '{"type":"result","result":"ok","total_cost_usd":true,"structured_output":[1]}',
    '{"type":"assistant","message":null}', '{"type":"assistant","message":{"content":[1]}}', '{"type":"user","message":{"content":7}}',
    '{"type":"user","message":{"content":[{"type":"tool_result","content":[{"text":1}]}]}}', "[" * 200_000, "null", '"\\ud800"',
]


@pytest.mark.parametrize("line", FORGED, ids=range(len(FORGED)))
def test_forged_lines_break_nothing(line):
    from agent_orchestrator.runner.claude import StreamParser
    from agent_orchestrator.security.redact import Redactor

    line = Redactor([]).redact_line(line)
    parser = StreamParser()
    parser.feed(line)
    assert parser.cost_usd == 0 and isinstance(parser.result_text, str) and parser.structured is None
    assert len(render_line(line) or "") < 5000


async def test_redaction_happens_before_lines_are_cut(config, fake_claude_env, tmp_path, monkeypatch):
    token = "runner-token-0123456789-abcdef"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", token)
    for fill in (135, 480, 990):
        fake_claude_env("write", FAKE_CLAUDE_CONTENT="x" * fill + token)
        col = Collector()
        res = await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path), col)
        assert not any(token[:8] in t for _, t in col.lines) and token[:8] not in res.result_text


@pytest.mark.parametrize("then,error", [("", "результат потерян"), ('{"type":"result","result":"fine","total_cost_usd":0.5}', None)])
async def test_oversized_line_is_skipped_but_a_lost_result_is_an_error(config, tmp_path, then, error):
    script = tmp_path / "claude_big"
    script.write_text(
        "#!/usr/bin/python3\nimport sys\n"
        """print('{"type":"result","result":"early","total_cost_usd":0.1}')\n"""
        """print('{"type":"result","result":"' + 'x' * (5 * 2**20) + '"}')\n"""
        f"print({then!r}, end='')\n")
    script.chmod(0o755)
    col = Collector()
    res = await ClaudeCodeRunner(config.model_copy(update={"claude_bin": str(script)}), DirectSandbox()).run(request(tmp_path), col)
    assert any("пропущена" in x for _, x in col.lines)
    if error:
        assert error in res.error
    else:
        assert res.error is None and res.result_text == "fine" and res.cost_usd == 0.5


def scripted(config, tmp_path, body):
    script = tmp_path / "claude_py"
    script.write_text("#!/usr/bin/python3\nimport json, signal, sys, time\ndef say(**d): print(json.dumps(d), flush=True)\n" + body)
    script.chmod(0o755)
    return config.model_copy(update={"claude_bin": str(script)})


async def test_actions_are_reported_before_the_run_ends(config, fake_claude_env, tmp_path):
    fake_claude_env("edit")
    events = []

    async def on_event(e):
        events.append(e)

    await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path), Collector(), on_event)
    assert [(e.kind, e.tool, e.file) for e in events] == [
        ("text", None, None), ("tool_use", "Read", "README.md"), ("tool_result", "Read", "README.md"),
        ("tool_use", "Write", "fake_change.txt"), ("tool_result", "Write", "fake_change.txt"), ("text", None, None),
    ]


async def test_a_skipped_line_is_noted_among_the_actions(config, tmp_path):
    cfg = scripted(config, tmp_path, "print('x' * (5 * 2**20))\nsay(type='result', result='ok')\n")
    events = []

    async def on_event(e):
        events.append(e)

    await ClaudeCodeRunner(cfg, DirectSandbox()).run(request(tmp_path), Collector(), on_event)
    assert [(e.tool, "пропущена" in e.payload) for e in events] == [("orchestrator", True)]


@pytest.mark.parametrize("how", ["cancel", "timeout"])
async def test_what_the_agent_said_last_is_not_lost(config, tmp_path, how):
    """The reader is far behind when the run is cut short."""
    cfg = scripted(config, tmp_path, """
def text(s): say(type="assistant", message={"content": [{"type": "text", "text": s}]})
for i in range(300): text(f"act {i}")
signal.signal(signal.SIGTERM, lambda *a: (text("last words"), sys.exit(1)))
text("ready")
time.sleep(60)
""")
    said, started = [], asyncio.Event()

    async def on_event(e):
        started.set()
        await asyncio.sleep(0.005)
        said.append(e.payload)

    run = asyncio.create_task(ClaudeCodeRunner(cfg, DirectSandbox()).run(request(tmp_path, snapshot(timeout_s=1)), Collector(), on_event))
    if how == "cancel":
        await started.wait()
        await asyncio.sleep(0.5)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        assert (await run).timed_out
    assert said == [f"act {i}" for i in range(300)] + ["ready", "last words"]


async def test_actions_are_redacted_before_they_are_parsed(config, fake_claude_env, tmp_path, monkeypatch):
    token = "runner-token-0123456789-abcdef"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", token)
    fake_claude_env("write", FAKE_CLAUDE_CONTENT=token)
    events = []

    async def on_event(e):
        events.append(e)

    await ClaudeCodeRunner(config, DirectSandbox()).run(request(tmp_path), Collector(), on_event)
    assert any("***" in e.payload for e in events) and not any(token[:8] in e.payload for e in events)


@pytest.mark.parametrize("how", ["cancel", "timeout"])
async def test_an_end_that_could_not_be_read_is_noted(config, tmp_path, monkeypatch, how):
    monkeypatch.setattr(claude, "DRAIN_S", 0.2)
    cfg = scripted(config, tmp_path, """
for i in range(300): say(type="assistant", message={"content": [{"type": "text", "text": f"act {i}"}]})
time.sleep(60)
""")
    events, started = [], asyncio.Event()

    async def on_event(e):
        events.append(e)
        started.set()
        await asyncio.sleep(0.05)

    run = asyncio.create_task(ClaudeCodeRunner(cfg, DirectSandbox()).run(request(tmp_path, snapshot(timeout_s=1)), Collector(), on_event))
    if how == "cancel":
        await started.wait()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        assert (await run).timed_out
    assert len(events) < 300 and events[-1].tool == "orchestrator" and "не прочитан" in events[-1].payload
