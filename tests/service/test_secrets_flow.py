"""Tokens and keys on their way through a real service: nothing reaches a commit, the database or the log."""
from __future__ import annotations

import logging

import pytest

from agent_orchestrator.api.protocol import ApiError
from agent_orchestrator.models import (
    Attempt, AttributionKind, Check, FindingIn, FindingStatus, Outcome, Project, Severity, Step, StepResult, TaskState,
)
from agent_orchestrator.security.redact import RedactingFormatter, Redactor
from agent_orchestrator.workspace.git import GitError
from agent_orchestrator.workspace.workspace import SecretsFound
from tests.fakes.security import StubbedSecurityService
from tests.security import keys
from tests.service.conftest import setup_project, step_until
from tests.service.test_service import add, git_out

OWN = "own-claude-token-value-0123456789"


@pytest.fixture
def own(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OWN)


@pytest.fixture
def service(own, cfg, sandbox, githost):
    s = StubbedSecurityService(cfg, sandbox=sandbox, githost_factory=lambda: githost, notifier_factory=lambda p: None)
    s.db.migrate()
    yield s
    s.db.close()


def everything_stored(svc) -> str:
    return "\n".join(svc.db._conn.iterdump())


@pytest.mark.parametrize("secret", [keys.GITHUB, keys.PEM, OWN])
async def test_planted_secret_reaches_neither_a_commit_nor_the_database(
    service, git_remote, fake_claude_env, secret, githost
):
    fake_claude_env("write", FAKE_CLAUDE_CONTENT=secret)
    project = await setup_project(service, git_remote)
    task = await step_until(service, (await add(service, project)).id)
    assert task.state == TaskState.BLOCKED and task.blocked_step == Step.DEV and task.head_commit is None
    attempts = service.db.list_attempts(task.id)
    assert [(a.step, a.outcome) for a in attempts] == [(Step.DEV, Outcome.crash)] * 3
    assert "settings.py:1" in attempts[0].error and all(a.commit_sha is None for a in attempts)
    found = service.db.list_findings(task.id)
    assert {(f.category, f.severity, f.file, f.line) for f in found} == {("secret", Severity.critical, "settings.py", 1)}
    assert {f.attribution.kind for f in found} == {AttributionKind.unknown}
    assert git_out(service.workspace.clone_path(project, task), "rev-list", "--all", "--count") == "1"  # the base only
    dump = everything_stored(service)
    for part in secret.split("\n"):
        assert part not in dump
    assert githost.calls == []


async def test_the_next_attempt_learns_what_to_remove(service, git_remote, fake_claude_env):
    state = fake_claude_env("write", FAKE_CLAUDE_CONTENT=keys.AWS)
    project = await setup_project(service, git_remote)
    task = await step_until(service, (await add(service, project)).id, states=(TaskState.DEV,))
    await service.engine.run_one_step(task)
    fake_claude_env("edit")
    task = await service.engine.run_one_step(task)
    assert task.state == TaskState.CHECKS and "settings.py:1" in (state / "prompt.txt").read_text()
    assert {f.status for f in service.db.list_findings(task.id)} == {FindingStatus.fixed}


async def test_exception_lets_a_false_positive_through_but_never_an_own_token(service, git_remote, fake_claude_env):
    project = await setup_project(service, git_remote, secret_exceptions=[keys.AWS, OWN, "settings.py"])
    fake_claude_env("write", FAKE_CLAUDE_CONTENT=keys.AWS)
    task = await step_until(service, (await add(service, project)).id, states=(TaskState.CHECKS,))
    assert task.head_commit
    service.db.update_task(task.id, state=TaskState.BLOCKED, blocked_step=Step.DEV)
    fake_claude_env("write", FAKE_CLAUDE_CONTENT=OWN)
    task = await step_until(service, (await add(service, project)).id)
    assert task.state == TaskState.BLOCKED and "токен сервиса" in service.db.list_attempts(task.id)[0].error


@pytest.mark.parametrize("fill", [480, 485, 490, 499])
async def test_a_token_across_the_summary_and_snippet_cuts(service, git_remote, fake_claude_env, fill):
    project = await setup_project(service, git_remote)
    fake_claude_env("edit")
    task = await step_until(service, (await add(service, project)).id, states=(TaskState.REVIEW,))
    ws, clone = service.workspace, service.workspace.clone_path(project, task)
    text = "x" * (fill - 6) + OWN
    (clone / "long.txt").write_text(text + "\n")
    git_out(clone, "add", "-A")
    git_out(clone, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", "planted")
    sha = git_out(clone, "rev-parse", "HEAD")
    got = await ws.blame(project, task, sha, "long.txt", 1, {sha: 1})
    assert got.snippet.endswith("***") and OWN[:5] not in got.snippet
    fake_claude_env("write", FAKE_CLAUDE_CONTENT=text)
    task = await step_until(service, (await add(service, project)).id, states=(TaskState.BLOCKED,))
    assert OWN[:8] not in everything_stored(service)


async def test_a_token_across_the_check_output_cut(service, git_remote, fake_claude_env):
    fake_claude_env("edit")
    # the detail keeps the last 4000 characters: the cut falls inside the token
    tail = 4000 - len(OWN) // 2
    project = await setup_project(service, git_remote, checks=[
        f"printf '%s' '{OWN}'; head -c {tail} /dev/zero | tr '\\0' y; echo; exit 1",
        "printf '%s\\n' " + " ".join(f"'{x}'" for x in keys.PEM.split("\n")) + "; exit 1",
    ])
    # the exact command is stored with the author's own token masked, so run the unmasked checks directly
    task = await step_until(service, (await add(service, project)).id, states=(TaskState.CHECKS,))
    checks = [Check(project_id=1, position=0, name="c", command=c.command.replace("***", OWN), timeout_s=30)
              for c in service.db.list_checks(project.id)]
    from agent_orchestrator.checks import run_checks
    res = await run_checks(service.workspace, project, task, checks, head=task.head_commit)
    first, second = res.findings
    assert OWN[-8:] not in first.detail and len(first.detail) <= 4000
    assert not any(b in second.detail for b in keys.PEM_BODY)


async def test_what_the_author_types_is_masked_too(service, git_remote):
    project = await setup_project(service, git_remote)
    await service.add_task(project.id, f"t {OWN}", f"d {OWN}", [f"c {OWN}"])
    assert OWN not in everything_stored(service)


async def test_errors_are_redacted_before_they_are_cut(service, git_remote, fake_claude_env):
    fake_claude_env("edit")
    project = await setup_project(service, git_remote)
    task = await step_until(service, (await add(service, project)).id, states=(TaskState.CHECKS,))

    class Raising:
        async def execute(self, ctx):
            raise RuntimeError(f"boom {OWN}")

    service.executors[Step.CHECKS] = Raising()
    task = await service.engine.run_one_step(task)
    assert service.db.list_attempts(task.id)[-1].error == "RuntimeError: boom ***"

    class Dirty:
        async def execute(self, ctx):
            return StepResult(outcome=Outcome.crash, error=OWN, summary=OWN, block_reason=f"r {OWN}", pr_url=f"https://x/{OWN}",
                              findings=[FindingIn(severity=Severity.critical, title=OWN, scenario=OWN, file=OWN, detail=OWN)])

    service.executors[Step.CHECKS] = Dirty()
    task = await service.engine.run_one_step(task)
    assert task.blocked_reason == "r ***" and task.pr_url == "https://x/***"
    assert OWN not in everything_stored(service)

    with pytest.raises(GitError) as e:  # git quotes a long argument; the cut must not split the token
        await service.workspace._clone_git(service.workspace.clone_path(project, task), "log", "z" * 1000 + OWN + "y" * 1985)
    assert OWN[-6:] not in str(e.value)


def test_service_log_hides_tokens_in_messages_arguments_and_tracebacks():
    fmt = RedactingFormatter(Redactor([OWN]), "%(levelname)s %(message)s")
    try:
        raise RuntimeError(f"inner {OWN}")
    except RuntimeError:
        import sys
        record = logging.LogRecord("n", logging.ERROR, "p", 1, "m %s", (OWN,), sys.exc_info())
    text = fmt.format(record)
    assert OWN not in text and "Traceback" in text and "inner ***" in text


async def test_checkpoint_itself_refuses(service, git_remote, fake_claude_env):
    """Whoever calls it: the scan is not the executor's to forget."""
    fake_claude_env("edit")
    project = await setup_project(service, git_remote)
    task = await step_until(service, (await add(service, project)).id, states=(TaskState.CHECKS,))
    (service.workspace.clone_path(project, task) / "k").write_text(keys.PEM)
    with pytest.raises(SecretsFound):
        await service.workspace.checkpoint(
            project, task, Attempt(id=9, task_id=task.id, step=Step.DEV, number=9),
            service.db.list_attempts(task.id)[0].agent_snapshot, task.head_commit)


async def test_bad_tool_path_is_refused_when_the_project_is_saved(service, git_remote):
    with pytest.raises(ApiError) as e:
        await service.save_project(Project(name="x", repo="o/x", remote_url=str(git_remote), sandbox_ro_paths=["~/.ssh"]), [])
    assert e.value.code == "validation_error"
