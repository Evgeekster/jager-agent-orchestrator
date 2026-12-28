"""The SECURITY step through a real service with a fake claude."""
from __future__ import annotations

import json

import pytest

from agent_orchestrator.api.protocol import ApiError
from agent_orchestrator.models import FindingStatus, Outcome, Role, Severity, Step, TaskState
from tests.service.conftest import setup_project, step_until
from tests.service.test_service import add, git_out


async def reach(svc, git_remote, fake_claude_env, sequence, states=(TaskState.HUMAN, TaskState.BLOCKED), **env):
    state = fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE=sequence, **env)
    project = await setup_project(svc, git_remote)
    return state, project, await step_until(svc, (await add(svc, project)).id, states=states)


def steps(svc, task):
    return [(a.step.value, a.outcome.value) for a in svc.db.list_attempts(task.id)]


def argv_of(state, n):
    return json.loads((state / "argv.jsonl").read_text().splitlines()[n])


async def test_clean_code_passes_through_security_to_the_pr(svc, git_remote, fake_claude_env):
    state, _, task = await reach(svc, git_remote, fake_claude_env, "edit,findings_none,findings_none")
    assert task.state == TaskState.HUMAN and task.pr_url
    assert steps(svc, task) == [(s, "ok") for s in ("DEV", "CHECKS", "REVIEW", "SECURITY", "PUBLISH")]
    argv = argv_of(state, 2)
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"  # although the agent row allows Edit
    system = argv[argv.index("--append-system-prompt") + 1]
    assert system.startswith("You are an independent security reviewer") and system.rstrip().endswith("p")
    schema = json.loads(argv[argv.index("--json-schema") + 1])
    item = schema["properties"]["findings"]["items"]
    assert "category" in item["required"] and "secret" in item["properties"]["category"]["enum"]
    review = argv_of(state, 1)
    assert "category" not in review[review.index("--json-schema") + 1]


async def test_high_returns_to_dev_and_everything_is_checked_again(svc, git_remote, fake_claude_env):
    state, _, task = await reach(
        svc, git_remote, fake_claude_env, "edit,findings_none,security_high,edit,findings_none,findings_none")
    assert task.state == TaskState.HUMAN and task.returns == 1
    assert steps(svc, task) == [
        ("DEV", "ok"), ("CHECKS", "ok"), ("REVIEW", "ok"), ("SECURITY", "fail"),
        ("DEV", "ok"), ("CHECKS", "ok"), ("REVIEW", "ok"), ("SECURITY", "ok"), ("PUBLISH", "ok")]
    [f] = svc.db.list_findings(task.id)
    assert (f.category, f.severity, f.status) == ("injection", Severity.high, FindingStatus.fixed)
    assert f.attribution.attempt_id == svc.db.list_attempts(task.id)[0].id


async def test_the_security_agent_does_not_see_the_reviewers_findings(svc, git_remote, fake_claude_env):
    state, _, task = await reach(svc, git_remote, fake_claude_env, "edit,findings_low,findings_none", states=(TaskState.PUBLISH,))
    prompt = (state / "prompt.txt").read_text()
    assert "fake_change.txt" in prompt and "Rename variable" not in prompt and "Implement the task" not in prompt


@pytest.mark.parametrize("scenario", ["security_secret_low", "security_secret"])
async def test_a_secret_blocks_at_once_and_a_retry_starts_from_a_clean_branch(
    svc, git_remote, fake_claude_env, githost, notifier, scenario
):
    _, project, task = await reach(
        svc, git_remote, fake_claude_env, f"edit,findings_none,{scenario},edit,findings_none,findings_none")
    leaked = task.head_commit
    assert task.state == TaskState.BLOCKED and task.tainted and task.blocked_step == Step.DEV
    assert (task.returns, task.crashes) == (0, 0) and task.pr_url is None
    assert "отзовите" in task.blocked_reason and "fake_change.txt:1" in task.blocked_reason
    [f] = svc.db.list_findings(task.id)
    assert (f.category, f.severity) == ("secret", Severity.critical)
    assert githost.calls == [] and git_out(git_remote, "branch", "--list", "ao/*") == ""
    await svc.outbox.run_once()
    assert any("отзовите" in t for t in notifier.sent)

    task = await svc.retry_task(task.id)
    assert (task.state, task.head_commit, task.tainted) == (TaskState.DEV, None, False)
    task = await step_until(svc, task.id)
    assert task.state == TaskState.HUMAN
    published = git_out(git_remote, "rev-list", f"main..{task.branch}").split()
    assert published == [task.head_commit] and leaked not in git_out(git_remote, "rev-list", "--all")
    assert git_out(git_remote, "rev-parse", f"{task.head_commit}^") == task.base_commit


@pytest.mark.parametrize("state", [TaskState.SECURITY, TaskState.PUBLISH])
async def test_a_tainted_task_is_never_judged_again_or_published(svc, git_remote, fake_claude_env, githost, state):
    """The service died between marking the task and finishing the step."""
    _, _, task = await reach(svc, git_remote, fake_claude_env, "edit,findings_none,findings_none", states=(TaskState.SECURITY,))
    svc.db.update_task(task.id, tainted=True, state=state)
    task = await svc.engine.run_one_step(task)
    assert task.state == TaskState.BLOCKED and task.blocked_step == Step.DEV and task.tainted
    assert githost.calls == []


async def test_answer_without_a_known_category_is_a_crash(svc, git_remote, fake_claude_env):
    _, _, task = await reach(svc, git_remote, fake_claude_env, "edit,findings_none,security_bad_category")
    assert task.state == TaskState.BLOCKED and task.blocked_step == Step.SECURITY
    last = svc.db.list_attempts(task.id)[-1]
    assert last.outcome == Outcome.crash and "category" in last.error and svc.db.list_findings(task.id) == []


async def test_minor_security_findings_are_only_counted_in_the_pr(svc, git_remote, fake_claude_env, githost):
    _, _, task = await reach(svc, git_remote, fake_claude_env, "edit,findings_low,security_minor")
    assert task.state == TaskState.HUMAN
    [body] = [c[1][4] for c in githost.calls if c[0] == "create_pr"]
    assert "Rename variable" in body and "безопасности: 2" in body
    for text in ("Verbose errors", "Old hash", "attacker", "config"):
        assert text not in body
    assert {f.status for f in svc.db.list_findings(task.id)} == {FindingStatus.reported}


async def test_a_security_agent_switched_off_midway_stops_the_task_with_a_reason(svc, git_remote, fake_claude_env, githost):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_none,findings_none")
    project = await setup_project(svc, git_remote)
    task = await step_until(svc, (await add(svc, project)).id, states=(TaskState.SECURITY,))
    agent = svc.db.active_agent(project.id, Role.security)
    await svc.save_agent(agent.model_copy(update={"active": False}))
    task = await step_until(svc, task.id)
    assert task.state == TaskState.BLOCKED and task.blocked_step == Step.SECURITY and task.crashes == 0
    assert "нет активного агента роли security" in task.blocked_reason and githost.calls == []
    assert len([a for a in svc.db.list_attempts(task.id) if a.step == Step.SECURITY]) == 1
    await svc.save_agent(agent.model_copy(update={"active": True}))
    await svc.retry_task(task.id)
    assert (await step_until(svc, task.id)).state == TaskState.HUMAN


async def test_security_cannot_be_switched_off(svc, git_remote):
    with pytest.raises((ApiError, ValueError)):
        await setup_project(svc, git_remote, enabled_steps=[Step.DEV, Step.CHECKS, Step.REVIEW, Step.PUBLISH])


async def test_security_sees_what_an_earlier_commit_of_the_branch_contained(svc, git_remote, fake_claude_env, githost):
    """Every commit of the branch is published, so a password removed in a later round is still leaked."""
    state = fake_claude_env("write", FAKE_CLAUDE_CONTENT="password = 'hunter2-old'")
    project = await setup_project(svc, git_remote)
    task = await step_until(svc, (await add(svc, project)).id, states=(TaskState.REVIEW,))
    fake_claude_env("findings_high")
    task = await svc.engine.run_one_step(task)
    fake_claude_env("write", FAKE_CLAUDE_CONTENT="password = ask()")
    task = await step_until(svc, task.id, states=(TaskState.REVIEW,))
    fake_claude_env("findings_none")
    task = await svc.engine.run_one_step(task)
    assert "hunter2-old" not in await svc.workspace.diff(project, task, task.head_commit)
    fake_claude_env("security_secret")
    task = await svc.engine.run_one_step(task)
    assert "hunter2-old" in (state / "prompt.txt").read_text()
    assert task.state == TaskState.BLOCKED and task.tainted
    abandoned = task.head_commit

    await svc.retry_task(task.id)  # the new branch does not contain the old commits: they are not shown any more
    fake_claude_env("write", FAKE_CLAUDE_CONTENT="password = ask()")
    task = await step_until(svc, task.id, states=(TaskState.REVIEW,))
    fake_claude_env("findings_none")
    task = await step_until(svc, task.id, states=(TaskState.PUBLISH,))
    prompt = (state / "prompt.txt").read_text()
    assert "hunter2-old" not in prompt and abandoned not in prompt and "ask()" in prompt
