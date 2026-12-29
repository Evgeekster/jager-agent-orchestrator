"""What a run through the real service leaves in the history, and what it must not leave there."""
from __future__ import annotations

import pytest

from agent_orchestrator.db.history import EVENT_MAX_BYTES
from agent_orchestrator.models import AttributionKind, Finding, FindingStatus, Outcome, Severity, Step, TaskState
from agent_orchestrator.review.prompts import dev_findings
from agent_orchestrator.service import executors
from agent_orchestrator.service.service import Service
from agent_orchestrator.workspace.git import GitError
from tests.conftest import _git
from tests.service.conftest import setup_project, step_until
from tests.service.test_service import add, git_out

TOKEN = "Zq7-own-token-Kx93-Wm52-Rv81-Bn64"
PART = 8  # characters of a token that must not survive a cut

FINDING = dict(severity=Severity.high, title="t", scenario="s")


@pytest.fixture
def service(monkeypatch, cfg, sandbox, githost):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    s = Service(cfg, sandbox=sandbox, githost_factory=lambda: githost, notifier_factory=lambda p: None)
    s.db.migrate()
    yield s
    s.db.close()


def assert_no_part_of_the_token(svc) -> None:
    dump = "\n".join(svc.db._conn.iterdump())
    assert [p for i in range(len(TOKEN) - PART + 1) if (p := TOKEN[i:i + PART]) in dump] == []


def seed(git_remote, name: str, text: str) -> None:
    work = git_remote.parent / "seed"
    (work / name).write_text(text)
    _git(work, "add", ".")
    _git(work, "commit", "-m", "more")
    _git(work, "push", str(git_remote), "main")


async def run(svc, git_remote, fake_claude_env, sequence, states=(TaskState.HUMAN, TaskState.BLOCKED), checks=None, **env):
    fake_claude_env("sequence", FAKE_CLAUDE_SEQUENCE=sequence, **env)
    project = await setup_project(svc, git_remote, checks)
    task = await step_until(svc, (await add(svc, project)).id, states)
    return project, task


def attempts(svc, task, step):
    return [svc.db.attempt_detail(a.id) for a in svc.db.list_attempts(task.id) if a.step == step]


# ---- prompts, inputs, commits ----


async def test_two_rounds_leave_prompts_inputs_commits_and_actions(service, git_remote, fake_claude_env):
    project, task = await run(service, git_remote, fake_claude_env, "edit,findings_high,edit,findings_none")
    assert task.state == TaskState.HUMAN
    one, two = attempts(service, task, Step.DEV)
    (bug,) = service.db.list_findings(task.id)
    assert one.input_findings == [] and [e.finding_id for e in two.input_findings] == [bug.id]
    assert bug.title in two.prompt and bug.title not in one.prompt and task.title in one.prompt
    clone = service.workspace.clone_path(project, task)
    commits = service.db.list_commits(task.id)
    assert [(c.attempt_id, c.sha, c.parent) for c in commits] == [
        (one.id, one.commit_sha, task.base_commit), (two.id, two.commit_sha, one.commit_sha)]
    assert [(f.path, f.added, f.deleted) for c in commits for f in c.files] == [("fake_change.txt", 1, 0)] * 2
    for c in commits:
        assert c.agent_name == "dev-1" and c.subject == git_out(clone, "log", "-1", "--format=%s", c.sha)
        assert service.db.find_commits(c.sha)[0].diff.strip() == git_out(clone, "diff", "--full-index", c.parent, c.sha).strip()
    for a in (one, two):
        assert [(e.kind, e.file) for e in service.db.read_events(a.id, 0, 100, file="fake_change.txt")] == [
            ("tool_use", "fake_change.txt"), ("tool_result", "fake_change.txt")]


async def test_readers_prompts_are_recorded_and_security_with_its_fixed_part(service, git_remote, fake_claude_env, sandbox):
    _, task = await run(service, git_remote, fake_claude_env, "edit,findings_low,findings_none")
    (review,), (security,) = attempts(service, task, Step.REVIEW), attempts(service, task, Step.SECURITY)
    assert "+change" in review.prompt and "+change" in security.prompt
    (sent,) = [s.argv[s.argv.index("--append-system-prompt") + 1] for s in sandbox.specs
               if any("independent security reviewer" in a for a in s.argv)]
    assert sent in security.prompt and security.prompt.index(sent) < security.prompt.index("+change")
    assert service.db.list_findings(task.id)  # an open one exists, but nobody showed it to SECURITY
    assert security.input_findings == [] and review.input_findings == []


async def test_only_findings_the_prompt_shows_are_inputs():
    def f(i, severity=Severity.high, status=FindingStatus.open):
        return Finding(id=i, task_id=1, attempt_id=1, status=status, **{**FINDING, "severity": severity})
    assert [x.id for x in dev_findings([f(1), f(2, Severity.low), f(3, status=FindingStatus.fixed), f(4)])] == [1, 4]


async def test_a_round_that_changes_nothing_has_no_commit(service, git_remote, fake_claude_env):
    _, task = await run(service, git_remote, fake_claude_env, "ok,findings_none")
    (dev,) = attempts(service, task, Step.DEV)
    assert dev.outcome == Outcome.ok and service.db.list_commits(task.id) == []


async def test_a_commit_that_cannot_be_read_back_closes_no_findings(service, git_remote, fake_claude_env, monkeypatch):
    _, task = await run(service, git_remote, fake_claude_env, "edit,findings_high,edit", states=(TaskState.REVIEW,))
    task = await service.engine.run_one_step(task)
    assert task.state == TaskState.DEV

    async def broken(*a):
        raise GitError("no diff")

    monkeypatch.setattr(service.workspace, "commit_diff", broken)
    task = await service.engine.run_one_step(task)
    assert [f.status for f in service.db.list_findings(task.id)] == [FindingStatus.open]
    last = attempts(service, task, Step.DEV)[-1]
    assert (last.outcome, last.commit_sha) == (Outcome.crash, None)
    assert task.head_commit == attempts(service, task, Step.DEV)[0].commit_sha


async def test_an_error_in_a_renamed_file_leads_to_the_actions_that_wrote_it(service, git_remote, fake_claude_env):
    _, task = await run(service, git_remote, fake_claude_env, "edit,findings_high,rename,findings_renamed,edit,findings_none")
    assert task.state == TaskState.HUMAN
    first = attempts(service, task, Step.DEV)[0]
    (fid,) = [f.id for f in service.db.list_findings(task.id) if f.file == "renamed.txt"]
    ctx = service.db.error_context(fid)
    assert ctx.error.attribution == AttributionKind.blame and ctx.error.origin_file == "fake_change.txt"
    assert ctx.introduced_by.id == first.id and ctx.commit.sha == first.commit_sha
    assert [e.tool for e in ctx.file_events] == ["Write", "Write"]


# ---- a token across every place where a text is cut ----


@pytest.mark.parametrize("limit", [500, EVENT_MAX_BYTES], ids=["summary", "event"])
@pytest.mark.parametrize("inside", [PART, len(TOKEN) // 2, len(TOKEN) - 1])
async def test_token_across_the_cut_of_what_the_agent_says(service, git_remote, fake_claude_env, limit, inside):
    _, task = await run(service, git_remote, fake_claude_env, "say,findings_none",
                        FAKE_CLAUDE_PAD=str(limit - inside), FAKE_CLAUDE_CONTENT=TOKEN)
    assert task.state == TaskState.HUMAN
    assert_no_part_of_the_token(service)
    (dev,) = attempts(service, task, Step.DEV)
    said = next(e for e in service.db.read_events(dev.id, 0, 10) if e.payload.startswith("xxx"))
    assert said.payload.endswith("***") and len(dev.summary) <= 500


@pytest.mark.parametrize("inside", [PART, len(TOKEN) // 2, len(TOKEN) - 1])
async def test_token_across_the_cut_of_a_check_output(service, git_remote, fake_claude_env, inside):
    """The end of the output is kept: 4000 characters."""
    pieces = " ".join(TOKEN[i:i + PART - 1] for i in range(0, len(TOKEN), PART - 1))
    command = f"printf '%s' {pieces}; head -c {4000 - inside} /dev/zero | tr '\\0' y; exit 1"
    _, task = await run(service, git_remote, fake_claude_env, "edit", states=(TaskState.DEV,), checks=[command])
    while not service.db.list_findings(task.id):
        task = await service.engine.run_one_step(task)
    (found,) = service.db.list_findings(task.id)
    assert found.detail.endswith("y" * 3000) and len(found.detail) <= 4000
    assert_no_part_of_the_token(service)


@pytest.mark.parametrize("inside", [PART, len(TOKEN) // 2, len(TOKEN) - 1])
async def test_token_across_the_cut_of_a_blamed_line(service, git_remote, fake_claude_env, inside):
    seed(git_remote, "README.md", "z" * (500 - inside) + TOKEN + "\n")
    _, task = await run(service, git_remote, fake_claude_env, "edit,findings_preexisting,edit,findings_none")
    (found,) = [f for f in service.db.list_findings(task.id) if f.file == "README.md"]
    assert found.attribution.snippet.startswith("zzz")
    assert_no_part_of_the_token(service)


@pytest.mark.parametrize("inside", [PART, len(TOKEN) // 2, len(TOKEN) - 1])
async def test_token_across_the_cut_of_a_diff(service, git_remote, fake_claude_env, monkeypatch, inside):
    """A new token never becomes a commit; one that was in the repository is still in the diff that removes it."""
    seed(git_remote, "old.txt", "z" * 100 + TOKEN + "\n")
    real, raw = service.workspace.commit_diff, []

    async def commit_diff(*a):
        diff = await real(*a)
        raw.append(diff)
        monkeypatch.setattr(executors, "DIFF_MAX_BYTES", diff.index(TOKEN) + inside)
        return diff

    monkeypatch.setattr(service.workspace, "commit_diff", commit_diff)
    _, task = await run(service, git_remote, fake_claude_env, "delete,findings_none", FAKE_CLAUDE_CONTENT="old.txt")
    (commit,) = service.db.list_commits(task.id)
    (commit,) = service.db.find_commits(commit.sha)
    assert TOKEN in raw[0] and "z***" in commit.diff
    assert_no_part_of_the_token(service)


async def test_a_long_diff_is_cut_and_says_so(service, git_remote, fake_claude_env, monkeypatch):
    monkeypatch.setattr(executors, "DIFF_MAX_BYTES", 40)
    _, task = await run(service, git_remote, fake_claude_env, "edit,findings_none")
    (commit,) = service.db.find_commits(service.db.list_commits(task.id)[0].sha)
    assert len(commit.diff) == 40 and commit.diff_truncated and commit.files
