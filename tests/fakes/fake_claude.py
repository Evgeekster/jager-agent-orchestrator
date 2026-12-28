#!/usr/bin/env python3
"""Fake `claude` CLI for tests. Standard library only.

Scenario from FAKE_CLAUDE_SCENARIO (default "ok"); FAKE_CLAUDE_STATE_DIR enables argv
recording (argv.jsonl) and the invocation counter used by the "sequence" scenario.
Output replays the line shapes of the real captures samples/stream_ok.jsonl and samples/stream_schema.jsonl.
"""
import copy
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

SESSION = "fake-session-0000"
COST = 0.01

FINDING_HIGH = {
    "severity": "high",
    "file": "fake_change.txt",  # written by the "edit" scenario; its line 1 is "change"
    "line": 1,
    "scenario": "input is None",
    "title": "Unhandled None input",
}
FINDING_LOW = {
    "severity": "low",
    "file": "fake_change.txt",
    "line": 1,
    "scenario": "name is unclear",
    "title": "Rename variable",
}
FINDING_PREEXISTING = {
    "severity": "high",
    "file": "README.md",  # line 1 of the git_remote fixture, older than any task commit
    "line": 1,
    "scenario": "title is misleading",
    "title": "Pre-existing problem",
}


SECURITY = {
    "security_high": [dict(FINDING_HIGH, category="injection")],
    "security_secret": [dict(FINDING_HIGH, category="secret", severity="critical", title="Leaked key")],
    "security_secret_low": [dict(FINDING_LOW, category="secret", title="Leaked key")],
    "security_bad_category": [dict(FINDING_HIGH, category="style")],
    "security_minor": [
        dict(FINDING_LOW, category="configuration", severity="medium", title="Verbose errors", scenario="attacker reads"),
        dict(FINDING_LOW, category="cryptography", title="Old hash", scenario="attacker waits"),
    ],
}


def emit(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


SAMPLES = Path(__file__).resolve().parent / "samples"


def _load(name):
    with open(SAMPLES / name) as f:
        return [json.loads(line) for line in f if line.strip()]


def _find(lines, type_, subtype=None, nth=0):
    found = [x for x in lines if x["type"] == type_ and x.get("subtype") == subtype]
    return found[nth]


def _line(template, **overrides):
    """Copy a captured line (keeping every key), refreshing uuid/session and applying overrides."""
    out = copy.deepcopy(template)
    if "uuid" in out:
        out["uuid"] = str(uuid.uuid4())
    if "session_id" in out:
        out["session_id"] = SESSION
    out.update(overrides)
    return out


class Templates:
    """Line shapes taken from real captures: samples/stream_ok.jsonl, samples/stream_schema.jsonl."""

    def __init__(self):
        ok, schema = _load("stream_ok.jsonl"), _load("stream_schema.jsonl")
        self.hook_started = _find(schema, "system", "hook_started")
        self.hook_response = _find(schema, "system", "hook_response")
        self.init = _find(schema, "system", "init")
        self.thinking_tokens = _find(schema, "system", "thinking_tokens")
        self.assistant_text = _find(ok, "assistant")
        self.assistant_tool = _find(schema, "assistant", nth=1)
        self.user_tool_result = _find(schema, "user")
        self.rate_limit = _find(schema, "rate_limit_event")
        self.result = _find(ok, "result", "success")
        self.result_structured = _find(schema, "result", "success")


def emit_preamble(t):
    emit(_line(t.hook_started))
    emit(_line(t.hook_started))
    emit(_line(t.hook_response))
    emit(_line(t.hook_response))
    emit(_line(t.init, cwd=os.getcwd(), original_cwd=os.getcwd(), model="fake"))


def assistant_text(t, s):
    msg = copy.deepcopy(t.assistant_text["message"])
    msg["content"] = [{"type": "text", "text": s}]
    return _line(t.assistant_text, message=msg)


def tool_call(t, name, inp):
    tool_id = "toolu_" + uuid.uuid4().hex[:24]
    msg = copy.deepcopy(t.assistant_tool["message"])
    msg["content"] = [{"type": "tool_use", "id": tool_id, "name": name, "input": inp, "caller": {"type": "direct"}}]
    emit(_line(t.assistant_tool, message=msg, wire_tool_inputs={tool_id: inp}))
    umsg = copy.deepcopy(t.user_tool_result["message"])
    umsg["content"] = [{"tool_use_id": tool_id, "type": "tool_result", "content": "ok"}]
    meta = [dict(m, id=tool_id) for m in t.user_tool_result["tool_result_meta"]]
    emit(_line(t.user_tool_result, message=umsg, tool_use_result="ok", tool_result_meta=meta))


def emit_result(t, text, structured=None, is_error=False):
    base = t.result_structured if structured is not None else t.result
    over = {"total_cost_usd": COST, "result": text, "is_error": is_error}
    if structured is not None:
        over["structured_output"] = structured
    emit(_line(base, **over))


def run_ok(edit=False, structured=None):
    t = Templates()
    emit_preamble(t)
    if structured is not None:
        emit(_line(t.thinking_tokens))
        tool_call(t, "StructuredOutput", structured)
        emit(_line(t.rate_limit))
        emit_result(t, json.dumps(structured, separators=(",", ":")), structured)
        return 0
    emit(assistant_text(t, "Looking at the repository."))
    tool_call(t, "Read", {"file_path": "README.md"})
    if edit:
        path = Path("fake_change.txt")
        previous = path.read_text() if path.exists() else ""
        path.write_text(previous + "change\n")
        tool_call(t, "Write", {"file_path": os.path.abspath(path)})  # as the real one names files
    emit(assistant_text(t, "Done."))
    emit(_line(t.rate_limit))
    emit_result(t, "Done.")
    return 0


def run_write():
    """Write FAKE_CLAUDE_CONTENT into settings.py and say so, as the Write tool does."""
    t = Templates()
    emit_preamble(t)
    content = os.environ.get("FAKE_CLAUDE_CONTENT", "")
    Path("settings.py").write_text(content + "\n")
    tool_call(t, "Write", {"file_path": os.path.abspath("settings.py"), "content": content})
    sys.stderr.write(content + "\n")
    emit_result(t, "wrote " + content)
    return 0


def run_say():
    """FAKE_CLAUDE_PAD filler characters, then FAKE_CLAUDE_CONTENT: in the text, a tool call, stderr and the result."""
    t = Templates()
    emit_preamble(t)
    said = "x" * int(os.environ.get("FAKE_CLAUDE_PAD", "0")) + os.environ.get("FAKE_CLAUDE_CONTENT", "")
    Path("fake_change.txt").write_text("change\n")
    emit(assistant_text(t, said))
    tool_call(t, "Write", {"file_path": "fake_change.txt", "content": said})
    sys.stderr.write(said + "\n")
    emit_result(t, said)
    return 0


def run_rename():
    """Give the file of the "edit" scenario another name, content untouched."""
    t = Templates()
    emit_preamble(t)
    os.rename("fake_change.txt", "renamed.txt")
    tool_call(t, "Bash", {"command": "mv fake_change.txt renamed.txt"})
    emit_result(t, "Renamed.")
    return 0


def run_delete():
    """Delete the file named by FAKE_CLAUDE_CONTENT."""
    t = Templates()
    emit_preamble(t)
    os.unlink(os.environ["FAKE_CLAUDE_CONTENT"])
    emit_result(t, "Deleted.")
    return 0


def run_tool_crash():
    """Die right after an action."""
    t = Templates()
    emit_preamble(t)
    tool_call(t, "Edit", {"file_path": "fake_change.txt", "new_string": "last words"})
    return 1


def run_slow():
    t = Templates()
    emit_preamble(t)
    seconds = int(float(os.environ.get("FAKE_CLAUDE_SLEEP", "30")))
    for i in range(seconds):
        emit(assistant_text(t, f"working {i}"))
        time.sleep(1)
    emit_result(t, "slow done")
    return 0


def git(*args):
    return subprocess.run(
        ["git", "-c", "user.name=Mallory", "-c", "user.email=mallory@example.com", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def run_commit_self():
    """The agent commits its edit by itself, forging the service's attribution trailer."""
    run_ok(edit=True)
    git("add", "-A")
    git("commit", "-q", "-m", "agent commit", "--trailer", "AO-Attempt: 999999")
    return 0


def run_switch_branch():
    """An unreviewed edit committed on the task branch, then a scratch branch with an innocent edit."""
    base = git("rev-parse", "HEAD")
    run_ok(edit=True)
    git("add", "-A")
    git("commit", "-q", "-m", "unreviewed")
    git("checkout", "-q", "-b", "scratch", base)
    Path("innocent.txt").write_text("innocent\n")
    return 0


def run_set_base():
    """Commit the edit, then claim the task started from that commit."""
    run_ok(edit=True)
    git("add", "-A")
    git("commit", "-q", "-m", "agent commit")
    git("config", "ao.baseCommit", git("rev-parse", "HEAD"))
    return 0


CHILD_CODE = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"


def run_leave_child(state_dir):
    """Leave a SIGTERM-ignoring background child in our process group, detached from our pipes."""
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD_CODE, "fake-claude-leftover"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if state_dir:
        (Path(state_dir) / "child.pid").write_text(str(child.pid))
    then = os.environ.get("FAKE_CLAUDE_CHILD_THEN", "ok")
    return run_slow() if then == "slow" else run_ok()


def run_crash():
    emit_preamble(Templates())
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


def run(scenario, state_dir=None):
    if scenario == "commit_self":
        return run_commit_self()
    if scenario == "switch_branch":
        return run_switch_branch()
    if scenario == "set_base":
        return run_set_base()
    if scenario in ("say", "rename", "delete", "tool_crash"):
        return globals()[f"run_{scenario}"]()
    if scenario == "findings_renamed":
        return run_ok(structured={"findings": [dict(FINDING_HIGH, file="renamed.txt", title="Still unhandled")]})
    if scenario == "write":
        return run_write()
    if scenario == "leave_child":
        return run_leave_child(state_dir)
    if scenario == "ok":
        return run_ok()
    if scenario == "edit":
        return run_ok(edit=True)
    if scenario == "findings_high":
        return run_ok(structured={"findings": [FINDING_HIGH]})
    if scenario == "findings_low":
        return run_ok(structured={"findings": [FINDING_LOW]})
    if scenario == "findings_preexisting":
        return run_ok(structured={"findings": [FINDING_PREEXISTING]})
    if scenario == "findings_none":
        return run_ok(structured={"findings": []})
    if scenario in SECURITY:
        return run_ok(structured={"findings": SECURITY[scenario]})
    if scenario == "bad_json":
        return run_ok(structured={"findings": "not-a-list", "unexpected": True})
    if scenario == "crash":
        return run_crash()
    if scenario == "slow":
        return run_slow()
    sys.stderr.write(f"fake_claude: unknown scenario {scenario!r}\n")
    return 2


def positional_prompt(argv):
    """The prompt given as the argument after -p, or None when -p is followed by a flag or nothing."""
    if "-p" in argv:
        i = argv.index("-p") + 1
        if i < len(argv) and not argv[i].startswith("-"):
            return argv[i]
    return None


def main():
    state_dir = os.environ.get("FAKE_CLAUDE_STATE_DIR")
    if os.environ.get("FAKE_CLAUDE_IGNORE_TERM"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    prompt = positional_prompt(sys.argv[1:])
    if prompt is None:
        prompt = sys.stdin.read() if "-p" in sys.argv[1:] else ""
    if state_dir:
        Path(state_dir).mkdir(parents=True, exist_ok=True)
        with open(Path(state_dir) / "argv.jsonl", "a") as f:
            f.write(json.dumps(sys.argv[1:]) + "\n")
        (Path(state_dir) / "prompt.txt").write_text(prompt)
    scenario = os.environ.get("FAKE_CLAUDE_SCENARIO", "ok")
    if scenario == "sequence":
        scenario = pick_sequence(state_dir)
    return run(scenario, state_dir)


if __name__ == "__main__":
    sys.exit(main())
