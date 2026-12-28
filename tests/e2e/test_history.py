"""The history of real runs: the real service and sandbox, fake claude."""
from __future__ import annotations

import asyncio
import json
import shutil

import pytest

from agent_orchestrator.api import protocol as p
from tests.fakes.fake_claude import SECURITY

pytestmark = pytest.mark.e2e

CHECKS = [("tests", "make test")]


def steps(d, step):
    return [a for a in d["attempts"] if a["step"] == step]


async def events(harness, attempt) -> list[dict]:
    return (await harness.call(p.ATTEMPT_EVENTS, attempt_id=attempt["id"]))["events"]


async def wait_events(harness, attempt, count: int) -> list[dict]:
    for _ in range(400):
        if len(got := await events(harness, attempt)) >= count:
            return got
        await asyncio.sleep(0.05)
    raise AssertionError(f"only {len(got)} actions were stored\n{harness.service_log()}")


def said(items: list[dict]) -> list[str]:
    return [e["payload"] for e in items if e["kind"] == "text" and e["tool"] is None]


async def test_two_rounds_with_a_stop_a_crash_and_a_rename(harness, git_remote):
    await harness.start_ready(
        "sequence", FAKE_CLAUDE_SLEEP="30",
        FAKE_CLAUDE_SEQUENCE="slow,tool_crash,edit,findings_high,rename,findings_renamed,edit,findings_none")
    tid = await harness.add_task(await harness.save_project("demo", git_remote, CHECKS))

    stopped = await harness.wait_dev_logging(tid)
    await harness.call(p.TASK_STOP, task_id=tid)
    log = (await harness.call(p.LOG_READ, attempt_id=stopped["id"], from_seq=0))["lines"]
    in_log = [ln["text"] for ln in log if ln["text"].startswith("working")]
    assert said(await events(harness, stopped)) == in_log != []

    await harness.call(p.TASK_RESUME, task_id=tid)
    d = await harness.wait_state(tid, "HUMAN")
    _, crashed, first, second, _ = steps(d, "DEV")
    assert (crashed["status"], crashed["outcome"]) == ("finished", "crash")
    assert [(e["kind"], e["tool"], e["file"]) for e in await events(harness, crashed)] == [
        ("tool_use", "Edit", "fake_change.txt"), ("tool_result", "Edit", "fake_change.txt")]

    shutil.rmtree(harness.clone("demo", tid))  # the history does not need the clone
    errors = (await harness.call(p.TASK_ERRORS, task_id=tid))["errors"]
    by_file = {e["file"]: e for e in errors}
    assert set(by_file) == {"fake_change.txt", "renamed.txt"}
    ctx = await harness.call(p.ERROR_CONTEXT, finding_id=by_file["renamed.txt"]["finding_id"])
    assert ctx["introduced_by"]["id"] == first["id"] and ctx["error"]["origin_file"] == "fake_change.txt"
    assert ctx["commit"]["sha"] == first["commit_sha"] and "+change" in ctx["commit"]["diff"]
    assert [e["tool"] for e in ctx["file_events"]] == ["Write", "Write"]
    renaming = await harness.call(p.COMMIT_GET, sha=second["commit_sha"])
    assert {f["path"] for f in renaming["files"]} == {"fake_change.txt", "renamed.txt"}
    prompt = await harness.call(p.ATTEMPT_GET, attempt_id=second["id"])
    assert [f["finding_id"] for f in prompt["input_findings"]] == [by_file["fake_change.txt"]["finding_id"]]
    assert by_file["fake_change.txt"]["title"] in prompt["prompt"]

    out = await harness.ao("errors", "show", str(ctx["error"]["finding_id"]))
    for text in ("renamed.txt:1", "В этом коммите файл назывался fake_change.txt", first["commit_sha"], "+change",
                 "вызов Write fake_change.txt", "не доказательство", "Implement the task in the working tree"):
        assert text in out, text
    kinds = [i["kind"] for i in (await harness.call(p.HISTORY_LIST, task_id=tid))["items"]]
    assert sorted(kinds) == ["commit"] * 3 + ["crash"] + ["finding"] * 2


async def test_a_killed_service_and_a_tainted_retry(harness, git_remote):
    env = dict(FAKE_CLAUDE_SLEEP="30",
               FAKE_CLAUDE_SEQUENCE="slow,edit,findings_none,security_secret,edit,findings_none,findings_none")
    await harness.start_ready("sequence", **env)
    tid = await harness.add_task(await harness.save_project("demo", git_remote, CHECKS))
    killed = await harness.wait_dev_logging(tid)
    before = await wait_events(harness, killed, 2)  # stored while the step still runs
    harness.kill9()
    await harness.start_ready("sequence", **env)

    d = await harness.wait_state(tid, "BLOCKED")
    after = await events(harness, killed)
    assert after[:len(before)] == before
    assert after[-1]["tool"] == "orchestrator" and "внезапно" in after[-1]["payload"]
    (security,) = steps(d, "SECURITY")
    prompt = (await harness.call(p.ATTEMPT_GET, attempt_id=security["id"]))["prompt"]
    assert "independent security reviewer" in prompt and "Look for vulnerabilities." in prompt and "+***" in prompt and "+change" not in prompt

    await harness.ao("task", "retry", str(tid))
    d = await harness.wait_state(tid, "HUMAN")
    _, leaked, clean = steps(d, "DEV")
    commits = (await harness.call(p.COMMIT_LIST, task_id=tid))["commits"]
    assert [(c["attempt_id"], c["sha"], c["parent"]) for c in commits] == [
        (a["id"], a["commit_sha"], d["task"]["base_commit"]) for a in (leaked, clean)]
    (error,) = (await harness.call(p.TASK_ERRORS, task_id=tid))["errors"]
    ctx = await harness.call(p.ERROR_CONTEXT, finding_id=error["finding_id"])
    assert ctx["introduced_by"]["id"] == leaked["id"] and ctx["commit"]["sha"] == leaked["commit_sha"]
    again = await harness.call(p.ATTEMPT_GET, attempt_id=clean["id"])
    assert error["status"] == "fixed" and again["input_findings"] == []  # the abandoned branch is no work for DEV
    assert SECURITY["security_secret"][0]["title"] not in again["prompt"]
    items = json.loads(await harness.ao("--json", "history", "--task", str(tid), "--security"))["items"]
    assert [(i["kind"], i["ref"]) for i in items] == [("finding", str(error["finding_id"]))]
