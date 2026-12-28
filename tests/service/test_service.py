from __future__ import annotations

import asyncio
import os

import grp
import pytest

from agent_orchestrator.api.protocol import ApiError
from agent_orchestrator.models import (
    STAGE1_STEPS,
    AttemptStatus, AttributionKind, Check, FindingStatus, LogStream, Outcome, Project, Step, TaskState,
)
from agent_orchestrator.service import service as service_mod
from tests.fakes.security import StubbedSecurityService
from tests.service.conftest import GITHUB_TOKEN, TELEGRAM_TOKEN, setup_project, step_until


async def add(svc, project, **kw):
    return await svc.add_task(project.id, "Добавить фичу", "описание", kw.get("criteria", ["работает"]))


async def test_task_goes_queued_to_human_with_one_return(svc, git_remote, fake_claude_env, githost, tokens):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_high,edit,findings_none")
    project = await setup_project(svc, git_remote, checks=['echo "tok=${AO_GITHUB_TOKEN:-none}"', "make test"])
    task = await add(svc, project)
    assert task.state == TaskState.QUEUED

    task = await step_until(svc, task.id)

    assert task.state == TaskState.HUMAN and task.returns == 1
    assert task.pr_url == "https://github.com/owner/demo/pull/1"
    assert [c[0] for c in githost.calls] == ["find_open_pr", "create_pr"]
    attempts = svc.db.list_attempts(task.id)
    assert [a.step for a in attempts] == [
        Step.DEV, Step.CHECKS, Step.REVIEW, Step.DEV, Step.CHECKS, Step.REVIEW, Step.SECURITY,
        Step.PUBLISH,
    ]
    assert all(a.status == AttemptStatus.finished for a in attempts)
    dev1, dev2 = attempts[0], attempts[3]
    assert dev1.base_sha == task.base_commit and dev1.commit_sha and dev1.commit_sha != dev1.base_sha
    assert dev2.base_sha == dev1.commit_sha and dev2.commit_sha != dev1.commit_sha
    assert task.head_commit == svc.db.get_attempt(attempts[-1].id).base_sha  # publish saw the final head

    # the review finding is attributed to the first DEV commit, found before round two touched the clone
    (err,) = await svc.task_errors(task.id)
    assert err.attribution == AttributionKind.blame
    assert err.introduced_commit == dev1.commit_sha
    assert err.introduced_attempt_id == dev1.id and err.introduced_step == Step.DEV
    assert err.introduced_agent_name == "dev-1" and err.attempt_step == Step.REVIEW
    assert err.snippet == "change" and err.commit_subject.startswith("ao: задача")
    assert err.status == FindingStatus.fixed  # round two fixed it

    # secrets never reach any log row, and the check saw no token in its environment
    texts = []
    for a in attempts:
        texts += [ln.text for ln in svc.db.read_log(a.id, 0, 5000)]
    assert any("tok=none" in t for t in texts)
    assert not any(GITHUB_TOKEN in t or TELEGRAM_TOKEN in t for t in texts)


async def test_dev_prompt_carries_open_findings_in_round_two(svc, git_remote, fake_claude_env):
    state = fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_high,edit,findings_none")
    project = await setup_project(svc, git_remote)
    task = await add(svc, project)
    task = await step_until(svc, task.id, states=(TaskState.DEV,), limit=3)  # QUEUED -> DEV
    task = await step_until(svc, task.id, states=(TaskState.REVIEW,))
    task = await svc.engine.run_one_step(task)  # REVIEW fails -> DEV
    assert task.state == TaskState.DEV and task.returns == 1
    await svc.engine.run_one_step(task)
    assert "Unhandled None input" in (state / "prompt.txt").read_text()


async def test_failed_check_is_attributed_to_the_checked_dev_commit(svc, git_remote, fake_claude_env):
    fake_claude_env("edit")
    project = await setup_project(
        svc, git_remote, checks=["printf 'fake_change.txt:1: boom\\n'; exit 1", "echo no location; exit 3"]
    )
    task = await add(svc, project)
    task = await step_until(svc, task.id, states=(TaskState.CHECKS,))
    task = await svc.engine.run_one_step(task)
    assert task.state == TaskState.DEV and task.returns == 1
    dev = svc.db.list_attempts(task.id)[0]
    errs = {e.title: e for e in await svc.task_errors(task.id)}
    located, bare = errs["check0"], errs["check1"]
    assert located.attribution == AttributionKind.blame and located.introduced_commit == dev.commit_sha
    assert located.file == "fake_change.txt" and located.line == 1 and located.snippet == "change"
    assert located.attempt_step == Step.CHECKS
    assert bare.attribution == AttributionKind.checked_commit and bare.introduced_commit == dev.commit_sha
    assert bare.introduced_attempt_id == dev.id and bare.file is None


async def test_preexisting_line_is_not_blamed_on_anyone(svc, git_remote, fake_claude_env):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_preexisting")
    project = await setup_project(svc, git_remote)
    task = await add(svc, project)
    task = await step_until(svc, task.id, states=(TaskState.REVIEW,))
    await svc.engine.run_one_step(task)
    (err,) = await svc.task_errors(task.id)
    assert err.attribution == AttributionKind.preexisting and err.introduced_attempt_id is None


async def test_crash_produces_no_findings_or_attribution(svc, git_remote, fake_claude_env):
    fake_claude_env("crash")
    project = await setup_project(svc, git_remote)
    task = await add(svc, project)
    task = await step_until(svc, task.id, states=(TaskState.DEV,), limit=3)
    task = await svc.engine.run_one_step(task)
    att = svc.db.list_attempts(task.id)[0]
    assert att.outcome == Outcome.crash and "exit code 1" in att.error
    assert task.state == TaskState.DEV and task.crashes == 1
    assert await svc.task_errors(task.id) == []


async def test_review_parse_error_is_a_crash(svc, git_remote, fake_claude_env):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="edit,bad_json")
    project = await setup_project(svc, git_remote)
    task = await add(svc, project)
    task = await step_until(svc, task.id, states=(TaskState.REVIEW,))
    task = await svc.engine.run_one_step(task)
    att = svc.db.list_attempts(task.id)[-1]
    assert att.step == Step.REVIEW and att.outcome == Outcome.crash
    assert task.state == TaskState.REVIEW and await svc.task_errors(task.id) == []


async def test_production_service_never_skips_security(cfg, git_remote, fake_claude_env, githost):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_none")
    s = service_mod.Service(cfg, githost_factory=lambda: githost)
    s.db.migrate()
    try:
        project = await setup_project(s, git_remote)
        task = await step_until(s, (await add(s, project)).id)
        assert task.state == TaskState.BLOCKED and task.blocked_step == Step.SECURITY
        assert s.db.list_attempts(task.id)[-1].error == "нет исполнителя шага SECURITY"
        assert githost.calls == []
    finally:
        s.db.close()


async def test_minor_findings_go_into_the_pr_and_become_reported(svc, git_remote, fake_claude_env, githost):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_low")
    project = await setup_project(svc, git_remote)
    task = await step_until(svc, (await add(svc, project)).id)
    assert task.state == TaskState.HUMAN and task.returns == 0
    body = githost.calls[-1][1][4]
    assert "Rename variable" in body
    assert [f.status for f in svc.db.list_findings(task.id)] == [FindingStatus.reported]


async def test_publish_without_github_token_crashes_clearly(cfg, git_remote, fake_claude_env, monkeypatch):
    monkeypatch.delenv("AO_GITHUB_TOKEN", raising=False)
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_none")
    s = StubbedSecurityService(cfg)
    s.db.migrate()
    try:
        project = await setup_project(s, git_remote)
        task = await step_until(s, (await add(s, project)).id, states=(TaskState.PUBLISH,))
        await s.engine.run_one_step(task)
        att = s.db.list_attempts(task.id)[-1]
        assert att.step == Step.PUBLISH and att.outcome == Outcome.crash and "нет токена GitHub" in att.error
    finally:
        s.db.close()


async def test_recovery_resets_the_clone_to_the_head_commit(svc, git_remote, fake_claude_env):
    fake_claude_env("edit")
    project = await setup_project(svc, git_remote)
    task = await step_until(svc, (await add(svc, project)).id, states=(TaskState.CHECKS,))
    clone = svc.workspace.clone_path(project, task)
    (clone / "junk.txt").write_text("half-done work")
    (clone / "fake_change.txt").write_text("garbage\n")
    attempt = svc.db.start_attempt(task.id, Step.CHECKS, None)  # a process died mid-step
    await svc.engine.recover()
    assert svc.db.get_attempt(attempt.id).status == AttemptStatus.interrupted
    assert not (clone / "junk.txt").exists()
    assert (clone / "fake_change.txt").read_text() == "change\n"


# ---- facade validation ----

async def test_add_task_needs_a_criterion(svc, git_remote):
    project = await setup_project(svc, git_remote)
    for bad in ([], ["  "]):
        with pytest.raises(ApiError) as e:
            await svc.add_task(project.id, "t", "d", bad)
        assert e.value.code == "validation_error"
    with pytest.raises(ApiError) as e:
        await svc.add_task(999, "t", "d", ["ok"])
    assert e.value.code == "not_found"


async def test_list_checks_returns_the_saved_checks_in_order(svc, git_remote):
    project = await setup_project(svc, git_remote, checks=["make lint", "make test"])
    assert [c.command for c in await svc.list_checks(project.id)] == ["make lint", "make test"]
    with pytest.raises(ApiError):
        await svc.list_checks(999)


async def test_save_project_validates_steps(svc, git_remote):
    bad = Project(name="x", repo="o/x", remote_url="/srv/git/x.git").model_copy(update={"enabled_steps": [Step.DEV]})
    with pytest.raises(ApiError) as e:
        await svc.save_project(bad, [])
    assert e.value.code == "validation_error"
    with_tests = Project(name="y", repo="o/y", remote_url="/srv/git/x.git").model_copy(
        update={"enabled_steps": [Step.TESTS, *STAGE1_STEPS]}
    )
    with pytest.raises(ApiError) as e:  # no TESTS executor in stage 1
        await svc.save_project(with_tests, [])
    assert e.value.code == "validation_error"
    await setup_project(svc, git_remote)
    with pytest.raises(ApiError) as e:  # duplicate name
        await svc.save_project(Project(name="demo", repo="o/z", remote_url="/srv/git/x.git"), [])
    assert e.value.code == "validation_error"


async def test_read_log_reports_attempt_status(svc, git_remote, fake_claude_env):
    fake_claude_env("edit")
    project = await setup_project(svc, git_remote)
    task = await step_until(svc, (await add(svc, project)).id, states=(TaskState.CHECKS,))
    dev = svc.db.list_attempts(task.id)[0]
    page = await svc.read_log(dev.id, 0, 1000)
    assert page.lines and page.attempt_status == AttemptStatus.finished
    assert page.next_seq == page.lines[-1].seq + 1
    assert (await svc.read_log(dev.id, page.next_seq, 10)).next_seq == page.next_seq
    with pytest.raises(ApiError):
        await svc.read_log(9999, 0, 10)
    detail = await svc.get_task(task.id)
    assert detail.task.id == task.id and len(detail.attempts) == 1


# ---- lifecycle ----

async def wait_for(cond, timeout=20.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.05)


async def test_run_serves_api_delivers_notifications_and_stops_on_event(
    svc, git_remote, fake_claude_env, notifier, cfg
):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_none")
    project = await setup_project(svc, git_remote)
    svc.outbox_interval_s = 0.05
    stop = asyncio.Event()
    runner = asyncio.create_task(svc.run(stop))
    try:
        await wait_for(lambda: cfg.socket_path.exists())
        assert oct(os.stat(cfg.socket_path).st_mode & 0o777) == "0o660"
        task = await add(svc, project)
        await wait_for(lambda: svc.db.get_task(task.id).state == TaskState.HUMAN)
        await wait_for(lambda: any("PR готов" in t for t in notifier.sent))
    finally:
        stop.set()
        await asyncio.wait_for(runner, 10)


async def test_stop_interrupts_running_attempt_and_keeps_task_state(svc, git_remote, fake_claude_env):
    fake_claude_env("slow", FAKE_CLAUDE_SLEEP="30")
    project = await setup_project(svc, git_remote)
    task = await add(svc, project)
    stop = asyncio.Event()
    runner = asyncio.create_task(svc.run(stop))
    await wait_for(lambda: (a := svc.db.running_attempts()) and a[0].step == Step.DEV)
    stop.set()
    await asyncio.wait_for(runner, 15)
    (att,) = svc.db.list_attempts(task.id)
    assert att.status == AttemptStatus.interrupted
    assert svc.db.get_task(task.id).state == TaskState.DEV


async def test_socket_group_is_applied_when_it_exists(svc, cfg, monkeypatch):
    group = grp.getgrgid(os.getgid()).gr_name
    monkeypatch.setattr(service_mod, "SOCKET_GROUP", group)
    stop = asyncio.Event()
    runner = asyncio.create_task(svc.run(stop))
    await wait_for(lambda: cfg.socket_path.exists())
    await asyncio.sleep(0.1)
    assert grp.getgrgid(os.stat(cfg.socket_path).st_gid).gr_name == group
    stop.set()
    await asyncio.wait_for(runner, 10)


async def test_missing_socket_group_is_not_an_error(svc, cfg, monkeypatch):
    monkeypatch.setattr(service_mod, "SOCKET_GROUP", "no-such-group-xyz")
    stop = asyncio.Event()
    runner = asyncio.create_task(svc.run(stop))
    await wait_for(lambda: cfg.socket_path.exists())
    stop.set()
    await asyncio.wait_for(runner, 10)


# ---- final review: the agent cannot choose what is reviewed, published or blamed ----

def git_out(repo, *args):
    import subprocess

    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


async def test_commit_self_checkpoint_is_service_authored_and_blamed_on_the_real_attempt(
    svc, git_remote, fake_claude_env
):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="commit_self,findings_high")
    project = await setup_project(svc, git_remote)
    task = await add(svc, project)
    task = await step_until(svc, task.id, states=(TaskState.REVIEW,))
    dev = svc.db.list_attempts(task.id)[0]
    clone = svc.workspace.clone_path(project, task)
    assert task.head_commit == dev.commit_sha
    assert git_out(clone, "rev-parse", f"{dev.commit_sha}^@").split() == [task.base_commit]
    assert git_out(clone, "log", "-1", "--format=%an", dev.commit_sha) == "dev-1"
    assert f"AO-Attempt: {dev.id}" in git_out(clone, "log", "-1", "--format=%B", dev.commit_sha)
    await svc.engine.run_one_step(task)  # REVIEW finds a problem on the agent's line
    (err,) = await svc.task_errors(task.id)
    assert err.attribution == AttributionKind.blame and err.introduced_commit == dev.commit_sha
    assert err.introduced_attempt_id == dev.id


async def test_switch_branch_publishes_exactly_the_reviewed_working_tree(svc, git_remote, fake_claude_env, githost):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="switch_branch,findings_none")
    project = await setup_project(svc, git_remote)
    task = await step_until(svc, (await add(svc, project)).id)
    assert task.state == TaskState.HUMAN
    attempts = svc.db.list_attempts(task.id)
    review = next(a for a in attempts if a.step == Step.REVIEW)
    dev = attempts[0]
    pushed = git_out(git_remote, "rev-parse", "refs/heads/ao/task-1")
    assert pushed == review.base_sha == task.head_commit == dev.commit_sha
    files = git_out(git_remote, "ls-tree", "--name-only", pushed).split()
    assert "innocent.txt" in files and "fake_change.txt" not in files  # nothing unreviewed is pushed


async def test_set_base_cannot_move_the_task_base_commit(svc, git_remote, fake_claude_env):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="set_base,findings_none")
    project = await setup_project(svc, git_remote)
    task = await add(svc, project)
    task = await step_until(svc, task.id, states=(TaskState.CHECKS,))
    base = task.base_commit
    assert base == git_out(git_remote, "rev-parse", "main")
    task = await step_until(svc, task.id, states=(TaskState.PUBLISH,))
    assert svc.db.get_task(task.id).base_commit == base
    assert "fake_change.txt" in await svc.workspace.diff(project, svc.db.get_task(task.id))
    prompt = (git_remote.parent / "fake_claude_state" / "prompt.txt").read_text()
    assert "fake_change.txt" in prompt  # the reviewer got a non-empty diff


async def test_check_command_cannot_move_the_task_base_commit(svc, git_remote, fake_claude_env):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE="edit,findings_none")
    project = await setup_project(svc, git_remote, checks=["git config ao.baseCommit $(git rev-parse HEAD)"])
    task = await add(svc, project)
    task = await step_until(svc, task.id, states=(TaskState.REVIEW,))
    base = git_out(git_remote, "rev-parse", "main")
    assert task.base_commit == base
    await svc.engine.run_one_step(task)
    assert svc.db.get_task(task.id).base_commit == base
    prompt = (git_remote.parent / "fake_claude_state" / "prompt.txt").read_text()
    assert "fake_change.txt" in prompt


async def test_save_project_rejects_option_like_and_credentialed_remote_urls(svc, tmp_path):
    for url in (f"--upload-pack=touch {tmp_path / 'X'}; false", "https://user:secret@github.com/o/r.git", "u"):
        with pytest.raises(ApiError) as e:
            await svc.save_project(Project(name="evil", repo="o/e", remote_url=url), [])
        assert e.value.code == "validation_error" and "secret" not in e.value.message
    assert svc.db.list_projects() == [] and not (tmp_path / "X").exists()


async def test_log_cap_comes_from_the_config(cfg, git_remote):
    s = service_mod.Service(cfg.model_copy(update={"log_cap_bytes": 100}))
    s.db.migrate()
    try:
        project = await setup_project(s, git_remote)
        task = await add(s, project)
        attempt = s.db.start_attempt(task.id, Step.CHECKS, None)
        for _ in range(5):
            s.db.append_log(attempt.id, LogStream.stdout, "x" * 40)
        lines = s.db.read_log(attempt.id, 0, 100)
        assert len(lines) == 3 and lines[-1].stream == LogStream.system  # two lines fit, then the cut marker
    finally:
        s.db.close()
