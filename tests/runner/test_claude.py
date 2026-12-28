import json
import os
import stat
import time
from pathlib import Path

import pytest

from agent_orchestrator.models import AgentSnapshot, LogStream, Role
from agent_orchestrator.runner.base import RunRequest
from agent_orchestrator.runner.claude import ClaudeCodeRunner, render_line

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
    res = await ClaudeCodeRunner(config).run(request(tmp_path, snap), Collector())
    argv = recorded_argv(state)
    assert argv[:2] == ["-p", "do the thing"]
    assert flag_value(argv, "--output-format") == "stream-json"
    assert "--verbose" in argv
    assert flag_value(argv, "--model") == "sonnet"
    assert flag_value(argv, "--setting-sources") == "user"
    assert "--no-session-persistence" in argv
    assert flag_value(argv, "--append-system-prompt") == "SYSTEM PROMPT"
    assert flag_value(argv, "--allowed-tools") == "Read,Edit,Bash"
    assert flag_value(argv, "--disallowed-tools") == "WebFetch"
    assert "--json-schema" not in argv
    assert res.exit_code == 0 and res.error is None


@pytest.mark.parametrize("role", [Role.reviewer, Role.security])
async def test_read_only_never_gets_write_tools(config, fake_claude_env, tmp_path, role):
    state = fake_claude_env("ok")
    snap = snapshot(role, allowed=["Read", "Edit", "Write", "NotebookEdit", "Bash", "Bash(git diff:*)", "Grep"])
    await ClaudeCodeRunner(config).run(request(tmp_path, snap), Collector())
    argv = recorded_argv(state)
    allowed = flag_value(argv, "--allowed-tools").split(",")
    disallowed = flag_value(argv, "--disallowed-tools").split(",")
    assert allowed == ["Read", "Grep"]
    for tool in ("Edit", "Write", "NotebookEdit", "Bash"):
        assert tool in disallowed


async def test_read_only_with_no_allowed_left_still_disallows(config, fake_claude_env, tmp_path):
    state = fake_claude_env("ok")
    snap = snapshot(Role.reviewer, allowed=["Bash"], disallowed=["Bash", "WebFetch"])
    await ClaudeCodeRunner(config).run(request(tmp_path, snap), Collector())
    argv = recorded_argv(state)
    assert "--allowed-tools" not in argv
    assert flag_value(argv, "--disallowed-tools").split(",") == ["Bash", "WebFetch", "Edit", "Write", "NotebookEdit"]


async def test_json_schema_flag(config, fake_claude_env, tmp_path):
    state = fake_claude_env("findings_none")
    schema = {"type": "object"}
    res = await ClaudeCodeRunner(config).run(request(tmp_path, json_schema=schema), Collector())
    assert json.loads(flag_value(recorded_argv(state), "--json-schema")) == schema
    assert res.structured == {"findings": []}


async def test_run_as_prefix(config, fake_claude_env, tmp_path):
    state = fake_claude_env("ok")
    wrapper = tmp_path / "wrap.sh"
    wrapper.write_text(f'#!/bin/sh\necho wrapped >> {state}/wrap.log\nexec "$@"\n')
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    cfg = config.model_copy(update={"run_as": [str(wrapper)]})
    res = await ClaudeCodeRunner(cfg).run(request(tmp_path), Collector())
    assert res.exit_code == 0
    assert (state / "wrap.log").read_text() == "wrapped\n"


async def test_lines_streamed_in_order_before_process_ends(config, fake_claude_env, tmp_path):
    fake_claude_env("slow", FAKE_CLAUDE_SLEEP="3")
    col = Collector()
    start = time.monotonic()
    res = await ClaudeCodeRunner(config).run(request(tmp_path), col)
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
    res = await ClaudeCodeRunner(config).run(request(tmp_path), Collector())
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
    res = await ClaudeCodeRunner(config).run(request(tmp_path, snap), Collector())
    assert time.monotonic() - start < 10
    assert res.timed_out is True
    assert res.error and "timed out" in res.error


async def test_timeout_kills_grandchildren(config, tmp_path):
    pidfile = tmp_path / "child.pid"
    script = tmp_path / "claude_sh"
    script.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > {pidfile}\nwait\n")
    script.chmod(0o755)
    cfg = config.model_copy(update={"claude_bin": str(script)})
    res = await ClaudeCodeRunner(cfg).run(request(tmp_path, snapshot(timeout_s=1)), Collector())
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
    res = await ClaudeCodeRunner(config).run(request(tmp_path), col)
    assert res.exit_code == 1
    assert res.timed_out is False
    assert "simulated failure" in res.error
    assert (LogStream.stderr, "fake claude crashed: simulated failure") in col.lines


async def test_tokens_absent_from_child_env(config, tmp_path, monkeypatch):
    monkeypatch.setenv("AO_GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("AO_TELEGRAM_TOKEN", "tg_secret")
    monkeypatch.setenv("KEEP_ME", "yes")
    script = tmp_path / "claude_env"
    script.write_text('#!/bin/sh\nenv\n')
    script.chmod(0o755)
    cfg = config.model_copy(update={"claude_bin": str(script)})
    col = Collector()
    await ClaudeCodeRunner(cfg).run(request(tmp_path, extra_env={"EXTRA": "1"}), col)
    env_text = "\n".join(t for _, t in col.lines)
    assert "AO_GITHUB_TOKEN" not in env_text and "AO_TELEGRAM_TOKEN" not in env_text
    assert "ghp_secret" not in env_text and "tg_secret" not in env_text
    assert "KEEP_ME=yes" in env_text and "EXTRA=1" in env_text


async def test_exit_zero_without_result_line_is_error(config, tmp_path):
    script = tmp_path / "claude_empty"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o755)
    cfg = config.model_copy(update={"claude_bin": str(script)})
    res = await ClaudeCodeRunner(cfg).run(request(tmp_path), Collector())
    assert res.exit_code == 0 and res.error
