"""Stage-1 acceptance: the real service process, fake claude, local bare remotes, file-backed git host."""
from __future__ import annotations

import asyncio

import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import follow_log

from .conftest import git_out, make_remote

pytestmark = pytest.mark.e2e

HAPPY = "edit,findings_none"


async def test_task_reaches_pr(harness, git_remote):
    await harness.start_ready("sequence", FAKE_CLAUDE_SEQUENCE=HAPPY)
    pid = await harness.save_project("demo", git_remote, [("tests", "make test")])
    tid = await harness.add_task(pid)

    d = await harness.wait_state(tid, "HUMAN")

    task = d["task"]
    assert task["pr_url"] and task["branch"] == f"ao/task-{tid}"
    [pr] = harness.prs()
    assert pr["repo"] == "owner/demo" and pr["branch"] == f"ao/task-{tid}" and pr["url"] == task["pr_url"]
    assert git_out(git_remote, "show", f"{task['branch']}:fake_change.txt") == "change\n"
    assert git_out(git_remote, "rev-parse", task["branch"]).strip() == task["head_commit"]


async def test_crash_resumes_same_step(harness, git_remote):
    await harness.start_ready("sequence", FAKE_CLAUDE_SEQUENCE="slow," + HAPPY, FAKE_CLAUDE_SLEEP="20")
    pid = await harness.save_project("demo", git_remote, [("tests", "make test")])
    tid = await harness.add_task(pid)
    first = await harness.wait_dev_logging(tid)
    stray = harness.clone("demo", tid) / "stray.txt"

    harness.kill9()
    stray.write_text("left by the dead run\n")  # the killed step may leave a dirty clone
    await harness.start_ready("sequence", FAKE_CLAUDE_SEQUENCE="slow," + HAPPY, FAKE_CLAUDE_SLEEP="20")

    d = await harness.wait_state(tid, "HUMAN")
    dev = [a for a in d["attempts"] if a["step"] == "DEV"]
    assert [a["number"] for a in dev] == [1, 2]
    assert dev[0]["id"] == first["id"] and dev[0]["status"] == "interrupted"
    assert dev[1]["status"] == "finished" and dev[1]["outcome"] == "ok"
    assert not stray.exists(), "the clone was not reset"
    assert d["task"]["pr_url"]


async def test_second_project_needs_no_code_change(harness, git_remote, tmp_path):
    other = make_remote(tmp_path / "other", "# other repo\n", "test:\n\t@test -f README.md\n")
    await harness.start_ready("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_none,edit,findings_none")
    p1 = await harness.save_project("demo", git_remote, [("tests", "make test")])
    t1 = await harness.add_task(p1)
    await harness.wait_state(t1, "HUMAN")

    p2 = await harness.save_project("second", other, [("readme", "test -f README.md"), ("tests", "make test")],
                                    repo="owner/second")
    t2 = await harness.add_task(p2, "Second project change")
    d = await harness.wait_state(t2, "HUMAN")

    assert p1 != p2 and d["task"]["pr_url"]
    assert {pr["repo"] for pr in harness.prs()} == {"owner/demo", "owner/second"}
    assert git_out(other, "show", f"ao/task-{t2}:fake_change.txt") == "change\n"
    assert "ao/task-" not in git_out(git_remote, "branch", "--list", f"ao/task-{t2}")


async def test_follow_log_survives_restart(harness, git_remote):
    env = dict(FAKE_CLAUDE_SEQUENCE="slow," + HAPPY, FAKE_CLAUDE_SLEEP="20")
    await harness.start_ready("sequence", **env)
    pid = await harness.save_project("demo", git_remote, [("tests", "make test")])
    tid = await harness.add_task(pid)
    attempt = await harness.wait_dev_logging(tid)

    seen: list[int] = []

    async def follow() -> None:
        async for line in follow_log(harness.socket, attempt["id"], 0, reconnect_delay=0.1):
            seen.append(line.seq)

    follower = asyncio.create_task(follow())
    try:
        for _ in range(200):  # received something over the live connection first
            if len(seen) >= 2:
                break
            await asyncio.sleep(0.05)
        assert len(seen) >= 2 and not follower.done()
        harness.kill9()
        await harness.start_ready("sequence", **env)
        await asyncio.wait_for(follower, 30)  # the attempt ends interrupted: follower drains and returns
    finally:
        follower.cancel()

    full = [ln["seq"] for ln in (await harness.call(p.LOG_READ, attempt_id=attempt["id"], from_seq=0, limit=5000))["lines"]]
    assert seen == sorted(set(seen)), "seqs must be strictly increasing"
    assert seen == full, "the follower must receive every stored line, no gaps"
    await harness.wait_state(tid, "HUMAN")


async def test_stop_resume_retry(harness, git_remote):
    await harness.start_ready(
        "sequence", FAKE_CLAUDE_SEQUENCE="slow,crash,crash,crash," + HAPPY, FAKE_CLAUDE_SLEEP="20"
    )
    pid = await harness.save_project("demo", git_remote, [("tests", "make test")])
    tid = await harness.add_task(pid)
    await harness.wait_dev_logging(tid)

    stopped = (await harness.call(p.TASK_STOP, task_id=tid))["task"]
    assert stopped["paused"] and stopped["state"] == "DEV"
    d = await harness.detail(tid)
    assert [(a["step"], a["status"]) for a in d["attempts"]] == [("DEV", "interrupted")]
    await asyncio.sleep(0.5)  # paused: the engine must not pick it up
    assert len((await harness.detail(tid))["attempts"]) == 1

    await harness.call(p.TASK_RESUME, task_id=tid)
    d = await harness.wait_state(tid, "BLOCKED")
    dev = [a for a in d["attempts"] if a["step"] == "DEV"]
    assert [a["number"] for a in dev] == [1, 2, 3, 4]
    assert [a["outcome"] for a in dev[1:]] == ["crash"] * 3
    assert d["task"]["crashes"] == 3 and d["task"]["blocked_reason"]

    await harness.call(p.TASK_RETRY, task_id=tid)
    d = await harness.wait_state(tid, "HUMAN")
    assert d["task"]["crashes"] == 0 and d["task"]["returns"] == 0 and d["task"]["pr_url"]


async def test_error_attribution(harness, git_remote):
    await harness.start_ready("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_high,edit,findings_none")
    pid = await harness.save_project("demo", git_remote, [("tests", "make test")])
    tid = await harness.add_task(pid)
    d = await harness.wait_state(tid, "HUMAN")

    first_dev = next(a for a in d["attempts"] if a["step"] == "DEV" and a["number"] == 1)
    errors = (await harness.call(p.TASK_ERRORS, task_id=tid))["errors"]
    [err] = [e for e in errors if e["file"] == "fake_change.txt"]
    assert err["attribution"] == "blame" and err["line"] == 1
    assert err["introduced_commit"] == first_dev["commit_sha"]
    assert err["introduced_attempt_id"] == first_dev["id"]
    assert (err["introduced_step"], err["introduced_attempt_number"]) == ("DEV", 1)
    assert (err["introduced_agent_name"], err["introduced_agent_role"], err["introduced_agent_model"]) == (
        "dev", "dev", "claude-sonnet-4-5")
    assert err["snippet"] == "change"

    out = await harness.ao("task", "errors", str(tid))
    assert first_dev["commit_sha"][:7] in out
    for text in ("dev (dev, claude-sonnet-4-5)", "DEV#1", "fake_change.txt:1", "change"):
        assert text in out

    log = git_out(git_remote, "log", f"main..ao/task-{tid}", "--format=%H%n%(trailers:only,unfold)%n--")
    commits = [c for c in log.split("--\n") if c.strip()]
    assert len(commits) == 2
    for c in commits:
        for key in ("AO-Task", "AO-Attempt", "AO-Step", "AO-Agent", "AO-Role", "AO-Model"):
            assert f"{key}: " in c, f"{key} missing in {c!r}"
        assert f"AO-Task: {tid}" in c and "AO-Agent: dev" in c and "AO-Model: claude-sonnet-4-5" in c


async def test_preexisting_finding_is_shown_as_such(harness, git_remote):
    await harness.start_ready("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_preexisting,edit,findings_none")
    pid = await harness.save_project("demo", git_remote, [("tests", "make test")])
    tid = await harness.add_task(pid)
    await harness.wait_state(tid, "HUMAN")

    errors = (await harness.call(p.TASK_ERRORS, task_id=tid))["errors"]
    [err] = [e for e in errors if e["file"] == "README.md"]
    assert err["attribution"] == "preexisting"
    out = await harness.ao("task", "errors", str(tid))
    assert "существовало до задачи" in out
