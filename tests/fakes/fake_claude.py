#!/usr/bin/env python3
"""Fake `claude` CLI for tests. Standard library only.

Scenario from FAKE_CLAUDE_SCENARIO (default "ok"); FAKE_CLAUDE_STATE_DIR enables argv
recording (argv.jsonl) and the invocation counter used by the "sequence" scenario.
Output is stream-json shaped like samples/stream_ok.jsonl.
"""
import json
import os
import sys
import time
from pathlib import Path

SESSION = "fake-session-0000"
COST = 0.01

FINDING_HIGH = {
    "severity": "high",
    "file": "src/app.py",
    "line": 10,
    "scenario": "input is None",
    "title": "Unhandled None input",
}
FINDING_LOW = {
    "severity": "low",
    "file": "src/app.py",
    "line": 3,
    "scenario": "name is unclear",
    "title": "Rename variable",
}


def emit(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def init_line():
    return {
        "type": "system", "subtype": "init", "cwd": os.getcwd(), "session_id": SESSION,
        "tools": ["Bash", "Edit", "Read", "Write"], "mcp_servers": [], "model": "fake",
        "permissionMode": "default", "claude_code_version": "0.0.0-fake",
        "uuid": "00000000-0000-4000-8000-000000000000",
    }


def assistant(content):
    return {
        "type": "assistant",
        "message": {
            "model": "fake", "id": "msg_fake", "type": "message", "role": "assistant",
            "content": content, "stop_reason": None, "usage": {"input_tokens": 1, "output_tokens": 1},
        },
        "parent_tool_use_id": None, "session_id": SESSION,
        "uuid": "00000000-0000-4000-8000-000000000001",
    }


def text(s):
    return assistant([{"type": "text", "text": s}])


def tool_use(name, inp):
    return assistant([{"type": "tool_use", "id": "toolu_fake", "name": name, "input": inp}])


def tool_result(s):
    return {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_fake", "content": s}]},
        "parent_tool_use_id": None, "session_id": SESSION,
        "uuid": "00000000-0000-4000-8000-000000000002",
    }


def result(result_text="ok", structured=None, is_error=False):
    out = {
        "type": "result", "subtype": "success" if not is_error else "error_during_execution",
        "is_error": is_error, "duration_ms": 10, "duration_api_ms": 5, "num_turns": 1,
        "result": result_text, "stop_reason": "end_turn", "session_id": SESSION,
        "total_cost_usd": COST, "usage": {"input_tokens": 1, "output_tokens": 1},
        "permission_denials": [], "terminal_reason": "completed",
        "uuid": "00000000-0000-4000-8000-000000000003",
    }
    if structured is not None:
        out["structured_output"] = structured
    return out


def run_ok(edit=False, structured=None):
    emit(init_line())
    emit(text("Looking at the repository."))
    emit(tool_use("Read", {"file_path": "README.md"}))
    emit(tool_result("# readme"))
    if edit:
        path = Path("fake_change.txt")
        previous = path.read_text() if path.exists() else ""
        path.write_text(previous + "change\n")
        emit(tool_use("Write", {"file_path": "fake_change.txt"}))
        emit(tool_result("written"))
    emit(text("Done."))
    emit(result("Done.", structured))
    return 0


def run_slow():
    emit(init_line())
    seconds = int(float(os.environ.get("FAKE_CLAUDE_SLEEP", "30")))
    for i in range(seconds):
        emit(text(f"working {i}"))
        time.sleep(1)
    emit(result("slow done"))
    return 0


def run_crash():
    emit(init_line())
    sys.stderr.write("fake claude crashed: simulated failure\n")
    sys.stderr.flush()
    return 1


def pick_sequence(state_dir):
    steps = [s for s in os.environ.get("FAKE_CLAUDE_SEQUENCE", "ok").split(",") if s]
    counter = Path(state_dir) / "counter" if state_dir else None
    n = int(counter.read_text()) if counter and counter.exists() else 0
    if counter:
        counter.write_text(str(n + 1))
    return steps[min(n, len(steps) - 1)]


def run(scenario):
    if scenario == "ok":
        return run_ok()
    if scenario == "edit":
        return run_ok(edit=True)
    if scenario == "findings_high":
        return run_ok(structured={"findings": [FINDING_HIGH]})
    if scenario == "findings_low":
        return run_ok(structured={"findings": [FINDING_LOW]})
    if scenario == "findings_none":
        return run_ok(structured={"findings": []})
    if scenario == "bad_json":
        return run_ok(structured={"findings": "not-a-list", "unexpected": True})
    if scenario == "crash":
        return run_crash()
    if scenario == "slow":
        return run_slow()
    sys.stderr.write(f"fake_claude: unknown scenario {scenario!r}\n")
    return 2


def main():
    state_dir = os.environ.get("FAKE_CLAUDE_STATE_DIR")
    if state_dir:
        Path(state_dir).mkdir(parents=True, exist_ok=True)
        with open(Path(state_dir) / "argv.jsonl", "a") as f:
            f.write(json.dumps(sys.argv[1:]) + "\n")
    scenario = os.environ.get("FAKE_CLAUDE_SCENARIO", "ok")
    if scenario == "sequence":
        scenario = pick_sequence(state_dir)
    return run(scenario)


if __name__ == "__main__":
    sys.exit(main())
