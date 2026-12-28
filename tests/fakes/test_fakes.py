import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from agent_orchestrator.models import Config, FindingBase
from agent_orchestrator.runner.base import AgentRunner, RunRequest, RunResult  # noqa: F401
from agent_orchestrator.workspace.githost import PullRequest
from tests.fakes.githost import FakeGitHost
from tests.fakes.notifier import FakeNotifier

FAKE = Path(__file__).parent / "fake_claude.py"
SAMPLE = Path(__file__).parent / "samples" / "stream_ok.jsonl"
SCHEMA_SAMPLE = Path(__file__).parent / "samples" / "stream_schema.jsonl"


class Findings(BaseModel):
    findings: list[FindingBase]


def run_fake(cwd, env_extra=None, args=("-p", "do it", "--output-format", "stream-json")):
    env = {**os.environ, **(env_extra or {})}
    return subprocess.run(
        [str(FAKE), *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60
    )


def parse(stdout):
    return [json.loads(line) for line in stdout.splitlines()]


def result_line(lines):
    results = [x for x in lines if x["type"] == "result"]
    assert len(results) == 1 and lines[-1] is results[0]
    return results[0]


def test_fake_claude_is_executable():
    assert os.access(FAKE, os.X_OK)
    assert FAKE.read_text().startswith("#!/usr/bin/env python3")


def test_sample_has_result_with_cost():
    lines = parse(SAMPLE.read_text())
    assert any(x["type"] == "system" and x["subtype"] == "init" for x in lines)
    assert result_line(lines)["total_cost_usd"] > 0


def test_schema_sample_carries_structured_output():
    res = result_line(parse(SCHEMA_SAMPLE.read_text()))
    assert res["structured_output"] == {"findings": []}


def shapes(lines):
    out = {}
    for x in lines:
        out.setdefault((x["type"], x.get("subtype")), set()).update(x)
    return out


@pytest.mark.parametrize(
    "scenario,sample", [("ok", SAMPLE), ("findings_none", SCHEMA_SAMPLE)]
)
def test_fake_emits_same_line_types_and_keys_as_real_capture(tmp_path, scenario, sample):
    real = shapes(parse(sample.read_text()))
    fake = shapes(parse(run_fake(tmp_path, {"FAKE_CLAUDE_SCENARIO": scenario}).stdout))
    for kind in [("system", "hook_started"), ("system", "hook_response"), ("system", "init"),
                 ("assistant", None), ("rate_limit_event", None), ("result", "success")]:
        assert kind in fake
        assert fake[kind] >= real[kind] - {"thinking_duration_ms", "thinking_display"}, kind
    assert ("user", None) in fake or scenario == "ok"


def test_ok_scenario(tmp_path):
    p = run_fake(tmp_path)
    assert p.returncode == 0
    lines = parse(p.stdout)
    assert {x["type"] for x in lines} >= {"system", "assistant", "result"}
    res = result_line(lines)
    assert res["total_cost_usd"] == 0.01 and res["is_error"] is False and res["subtype"] == "success"
    assert not (tmp_path / "fake_change.txt").exists()
    # same key set as the real sample for the result line
    sample_res = result_line(parse(SAMPLE.read_text()))
    assert set(sample_res) <= set(res)


def test_edit_scenario_changes_file(tmp_path):
    assert run_fake(tmp_path, {"FAKE_CLAUDE_SCENARIO": "edit"}).returncode == 0
    assert (tmp_path / "fake_change.txt").exists()
    first = (tmp_path / "fake_change.txt").read_text()
    run_fake(tmp_path, {"FAKE_CLAUDE_SCENARIO": "edit"})
    assert (tmp_path / "fake_change.txt").read_text() != first  # modified, not just created


@pytest.mark.parametrize(
    "scenario,severities",
    [("findings_high", {"high"}), ("findings_low", {"low"}), ("findings_none", set())],
)
def test_findings_scenarios(tmp_path, scenario, severities):
    res = result_line(parse(run_fake(tmp_path, {"FAKE_CLAUDE_SCENARIO": scenario}).stdout))
    findings = res["structured_output"]["findings"]
    parsed = Findings.model_validate({"findings": findings}).findings
    assert {f.severity.value for f in parsed} == severities


@pytest.mark.parametrize(
    "scenario,file", [("findings_high", "fake_change.txt"), ("findings_low", "fake_change.txt"),
                      ("findings_preexisting", "README.md")],
)
def test_findings_point_at_known_file_line_1(tmp_path, scenario, file):
    res = result_line(parse(run_fake(tmp_path, {"FAKE_CLAUDE_SCENARIO": scenario}).stdout))
    (f,) = Findings.model_validate(res["structured_output"]).findings
    assert (f.file, f.line) == (file, 1)


def test_edit_line_1_is_fixed_text(tmp_path):
    run_fake(tmp_path, {"FAKE_CLAUDE_SCENARIO": "edit"})
    assert (tmp_path / "fake_change.txt").read_text().splitlines()[0] == "change"


def test_bad_json_scenario(tmp_path):
    res = result_line(parse(run_fake(tmp_path, {"FAKE_CLAUDE_SCENARIO": "bad_json"}).stdout))
    with pytest.raises(ValidationError):
        Findings.model_validate(res["structured_output"])


def test_crash_scenario(tmp_path):
    p = run_fake(tmp_path, {"FAKE_CLAUDE_SCENARIO": "crash"})
    assert p.returncode == 1 and p.stderr.strip()


def test_slow_scenario_emits_lines_per_second(tmp_path):
    p = run_fake(tmp_path, {"FAKE_CLAUDE_SCENARIO": "slow", "FAKE_CLAUDE_SLEEP": "2"})
    lines = parse(p.stdout)
    assert len([x for x in lines if x["type"] == "assistant"]) >= 2
    result_line(lines)


def test_argv_recorded_and_sequence_advances(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    env = {
        "FAKE_CLAUDE_SCENARIO": "sequence",
        "FAKE_CLAUDE_SEQUENCE": "findings_high,findings_none,crash",
        "FAKE_CLAUDE_STATE_DIR": str(state),
    }
    outs = [run_fake(tmp_path, env, ("--model", "haiku", "-p", f"call {i}")) for i in range(4)]
    assert [o.returncode for o in outs] == [0, 0, 1, 1]  # last repeats final entry
    assert len(result_line(parse(outs[0].stdout))["structured_output"]["findings"]) == 1
    assert result_line(parse(outs[1].stdout))["structured_output"]["findings"] == []
    argvs = [json.loads(x) for x in (state / "argv.jsonl").read_text().splitlines()]
    assert len(argvs) == 4 and argvs[0] == ["--model", "haiku", "-p", "call 0"]


def test_unknown_flags_ignored(tmp_path):
    p = run_fake(tmp_path, args=("--weird", "x", "-p", "--allowedTools", "Read", "Edit", "final prompt"))
    assert p.returncode == 0


def test_config_fixture(config: Config, tmp_path):
    assert config.run_as == []
    assert Path(config.claude_bin) == FAKE.resolve()
    assert str(config.db_path).startswith(str(tmp_path))


def test_git_remote_is_cloneable(git_remote, tmp_path):
    dest = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(git_remote), str(dest)], check=True)
    assert (dest / "README.md").exists()
    subprocess.run(["make", "test"], cwd=dest, check=True, capture_output=True)


def test_fake_claude_env_helper(fake_claude_env, tmp_path):
    state = fake_claude_env("findings_high")
    assert (state / "argv.jsonl").exists() is False
    p = run_fake(tmp_path)
    assert result_line(parse(p.stdout))["structured_output"]["findings"]
    assert (state / "argv.jsonl").exists()


async def test_fake_githost():
    host = FakeGitHost()
    assert await host.find_open_pr("o/r", "b") is None
    pr = await host.create_pr("o/r", "b", "main", "t", "body")
    assert isinstance(pr, PullRequest) and pr.state == "open"
    assert await host.find_open_pr("o/r", "b") == pr
    assert await host.find_open_pr("o/r", "other") is None
    assert [c[0] for c in host.calls] == ["find_open_pr", "create_pr", "find_open_pr", "find_open_pr"]
    pr.state = "closed"
    assert await host.find_open_pr("o/r", "b") is None


async def test_fake_notifier_records_and_fails():
    n = FakeNotifier(fail_times=2)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await n.send("x")
    await n.send("hello")
    assert n.sent == ["hello"] and n.attempts == 3
