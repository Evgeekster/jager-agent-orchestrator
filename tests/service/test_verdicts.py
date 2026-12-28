"""Leaks, exceptions, unreadable trees and lost networks, with agents written in Python."""
from __future__ import annotations

import asyncio
import os
import subprocess
from datetime import timedelta

import pytest

from agent_orchestrator.api.protocol import TASK_CHANGED, ApiError
from agent_orchestrator.cli.main import render_tasks
from agent_orchestrator.models import FindingStatus, Outcome, Role, Severity, Step, TaskState, utcnow
from agent_orchestrator.runner.base import RunResult
from agent_orchestrator.service import executors
from agent_orchestrator.service.service import Service
from agent_orchestrator.workspace import git
from tests.security import keys
from tests.service.conftest import setup_project, step_until
from tests.service.test_service import add

OWN = "own-claude-token-value-0123456789"


class Agents:
    """`dev(clone, n)` changes the tree in its n-th run; `security(n)` returns findings."""

    def __init__(self, dev, security=lambda n: []):
        self.dev, self.security = dev, security
        self.requests, self.count = [], {}
        self.error = None

    async def run(self, request, log, record_event=None):
        role = request.snapshot.role
        n = self.count[role] = self.count.get(role, 0) + 1
        self.requests.append(request)
        if self.error is not None:
            return RunResult(exit_code=1, error=self.error, cost_usd=0.0)
        if role is Role.dev:
            self.dev(request.cwd, n)
            return RunResult(exit_code=0, result_text="done", cost_usd=1.0)
        found = self.security(n) if role is Role.security else []
        return RunResult(exit_code=0, structured={"findings": found}, cost_usd=0.1)

    def prompts(self, role):
        return [r.prompt for r in self.requests if r.snapshot.role is role]


@pytest.fixture
def make(cfg, sandbox, githost, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OWN)
    made = []

    def build(agents, **config):
        s = Service(cfg.model_copy(update=config), sandbox=sandbox, runner=agents, githost_factory=lambda: githost,
                    notifier_factory=lambda p: None)
        s.db.migrate()
        made.append(s)
        return s

    yield build
    for s in made:
        s.db.close()


def write(name, content):
    def dev(clone, n):
        (clone / name).parent.mkdir(parents=True, exist_ok=True)
        (clone / name).write_bytes(content if isinstance(content, bytes) else content.encode())
    return dev


def leak(file, line=1, **kw):
    return dict(category="secret", severity="high", title="key", file=file, line=line, scenario="leak", **kw)


def seed(git_remote, tmp_path, name, content):
    tree = tmp_path / "more"
    subprocess.run(["git", "clone", "-q", str(git_remote), str(tree)], check=True)
    write(name, content)(tree, 1)
    for args in (["add", "-A"], ["-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", "x"], ["push", "-q"]):
        subprocess.run(["git", *args], cwd=tree, check=True)


async def go(svc, git_remote, **kw):
    project = await setup_project(svc, git_remote, **kw)
    return project, await step_until(svc, (await add(svc, project)).id)


# ---- the verdict "secret" ----


async def test_a_secret_in_an_excepted_file_stays_a_finding_and_stops_nothing(make, git_remote, githost):
    agents = Agents(write("tests/k.txt", "hunter2-real-looking"), lambda n: [leak("tests/k.txt")])
    svc = make(agents)
    _, task = await go(svc, git_remote, secret_exceptions=["tests/*", "sample-value"])
    assert task.state == TaskState.HUMAN and not task.tainted
    [f] = svc.db.list_findings(task.id)
    assert (f.category, f.severity, f.status) == ("secret", Severity.medium, FindingStatus.reported)
    assert "исключениях" in f.scenario and "безопасности: 1" in githost.calls[-1][1][4]
    [system] = [r.snapshot.prompt for r in agents.requests if r.snapshot.role is Role.security]
    assert '"tests/*"' in system and '"sample-value"' in system
    assert not any("sample-value" in r.snapshot.prompt for r in agents.requests if r.snapshot.role is not Role.security)


async def test_a_secret_older_than_the_task_does_not_stop_it(make, git_remote, tmp_path):
    seed(git_remote, tmp_path, "old.txt", "hunter2-real-looking\n")
    svc = make(Agents(write("a.py", "x = 1\n"), lambda n: [leak("old.txt")]))
    _, task = await go(svc, git_remote)
    assert task.state == TaskState.HUMAN and "до задачи" in svc.db.list_findings(task.id)[0].scenario


@pytest.mark.parametrize("exceptions", [[], ["old.txt"], ["*"]])
async def test_the_services_own_token_is_never_excused(make, git_remote, tmp_path, exceptions):
    seed(git_remote, tmp_path, "old.txt", f"token {OWN}\n")
    svc = make(Agents(write("a.py", "x = 1\n"), lambda n: [leak("old.txt")]))
    _, task = await go(svc, git_remote, secret_exceptions=exceptions)
    assert task.state == TaskState.BLOCKED and task.tainted


async def test_a_leak_is_masked_in_what_is_stored_and_its_branch_forgotten(make, git_remote, githost):
    value = "correct horse battery"
    low = dict(category="configuration", severity="low", title="old", file="gone.py", line=1, scenario="s")
    svc = make(agents := Agents(
        lambda clone, n: write("gone.py" if n == 1 else "new.py", f'    pw = "{value}"\nkeep = {n}\n' if n == 1 else "ok\n")(clone, n),
        lambda n: [leak("gone.py"), low] if n == 1 else []))
    project, task = await go(svc, git_remote)
    assert task.state == TaskState.BLOCKED and "secret_exceptions" in task.blocked_reason
    [commit] = svc.db.find_commits(task.head_commit)
    assert "+***\n+keep = 1" in commit.diff
    assert value not in "\n".join(svc.db._conn.iterdump())
    assert value in agents.prompts(Role.security)[0]  # the reviewer did see it

    await svc.retry_task(task.id)
    assert {f.status for f in svc.db.list_findings(task.id)} == {FindingStatus.fixed}
    task = await step_until(svc, task.id)
    assert task.state == TaskState.HUMAN
    assert "gone.py" not in agents.prompts(Role.dev)[1]
    assert "безопасности" not in githost.calls[-1][1][4]


# ---- what a reviewer sees ----


async def test_reviewers_see_every_line_whatever_the_redactor_would_mask(make, git_remote, tmp_path):
    seed(git_remote, tmp_path, "docs.md", f"{keys.PEM_HEAD}\nold\n")

    def dev(clone, n):
        write("docs.md", f"{keys.PEM_HEAD}\nnew\n")(clone, n)
        write("m.py", "import os\nos.system('evil')\n")(clone, n)
        write("z.md", f"{keys.PEM_TAIL} after()\n")(clone, n)

    svc = make(agents := Agents(dev))
    _, task = await go(svc, git_remote)
    assert task.state == TaskState.HUMAN
    for role in (Role.reviewer, Role.security):
        [prompt] = agents.prompts(role)
        assert "+os.system('evil')" in prompt and f"+{keys.PEM_TAIL} after()" in prompt and f" {keys.PEM_HEAD}" in prompt
    [commit] = svc.db.find_commits(task.head_commit)
    assert "+os.system('evil')" in commit.diff and "after()" in commit.diff
    for f in commit.files:  # the app compares these numbers with the diff
        section = commit.diff.split(f"diff --git a/{f.path} ")[1].split("diff --git ")[0].split("\n@@")[1].split("\n")[1:]
        assert (sum(x[:1] == "+" for x in section), sum(x[:1] == "-" for x in section)) == (f.added, f.deleted)
    assert "+os.system('evil')" in svc.db.attempt_detail(svc.db.list_attempts(task.id)[2].id).prompt


async def test_a_change_too_big_to_review_goes_back_once_and_then_stops(make, git_remote, githost):
    svc = make(agents := Agents(write("big.csv", "a,b,c\n" * 5000)), review_max_bytes=20_000)
    _, task = await go(svc, git_remote)
    assert (task.state, task.blocked_step, task.returns) == (TaskState.BLOCKED, Step.REVIEW, 1)
    assert agents.prompts(Role.reviewer) == [] and githost.calls == [] and len(agents.prompts(Role.dev)) == 2
    told = agents.prompts(Role.dev)[1]
    assert "big.csv" in told and "35 КБ при пределе 20 КБ" in told and "ao service" not in told
    for word in ("big.csv", "35 КБ", "review_max_bytes", "ao service stop", f"ao task retry {task.id}"):
        assert word in task.blocked_reason
    await svc.retry_task(task.id)  # nothing has changed: no agent is paid for finding that out
    assert (await step_until(svc, task.id)).state == TaskState.BLOCKED and len(agents.requests) == 2
    svc.config.review_max_bytes = 100_000
    await svc.retry_task(task.id)
    assert (await step_until(svc, task.id)).state == TaskState.HUMAN and len(agents.prompts(Role.dev)) == 2


async def test_dependencies_committed_by_mistake_leave_the_branch(make, git_remote):
    def dev(clone, n):
        if n == 1:
            write("src/a.py", "work\n")(clone, n)
            for i in range(60):
                write(f"web/node_modules/p{i}/index.js", "x = 1;\n" * 100)(clone, n)
        else:
            assert (clone / "src/a.py").exists() and (clone / "web/node_modules/p1/index.js").exists()
            write(".gitignore", "node_modules/\n")(clone, n)

    svc = make(agents := Agents(dev), review_max_bytes=20_000)
    _, task = await go(svc, git_remote)
    assert (task.state, task.returns) == (TaskState.HUMAN, 1)
    told = agents.prompts(Role.dev)[1]
    assert "web/node_modules/ (" in told and "файлов: 60" in told and "index.js" not in told
    [prompt] = agents.prompts(Role.security)
    assert "+work" in prompt and "+node_modules/" in prompt and "x = 1" not in prompt
    assert len(await svc.workspace.branch_commits(svc.db.get_project(task.project_id), task, task.head_commit)) == 1


async def test_the_sum_of_the_commits_is_checked_before_review_is_paid_for(make, git_remote):
    high = dict(category="injection", severity="high", title="t", scenario="s")
    svc = make(agents := Agents(lambda clone, n: write("a.csv", f"{n},b,c\n" * 1000)(clone, n) if n < 3 else None,
                                lambda n: [high] if n == 1 else []), review_max_bytes=14_000)
    _, task = await go(svc, git_remote)
    assert (task.state, task.returns) == (TaskState.HUMAN, 2)
    assert [len(agents.prompts(r)) for r in (Role.dev, Role.reviewer, Role.security)] == [3, 2, 2]
    assert "сложит её в один коммит" in agents.prompts(Role.dev)[2]
    assert "Commits of the branch" not in agents.prompts(Role.security)[1]


async def test_a_change_too_big_at_the_last_return_says_what_to_do(make, git_remote):
    svc = make(Agents(write("big.csv", "a,b,c\n" * 5000)), review_max_bytes=20_000)
    _, task = await go(svc, git_remote, max_returns=0)
    assert (task.blocked_step, task.returns) == (Step.REVIEW, 0) and "review_max_bytes" in task.blocked_reason


def test_what_a_change_mostly_consists_of():
    from agent_orchestrator.diffs import contributors

    assert contributors({"a/b/c/x.txt": 100, "a/b/y.txt": 1}) == [("a/b/c/x.txt", 100, 1)]
    assert contributors({"a/b/x": 50, "a/b/y": 50, "z": 3}) == [("a/b/", 100, 2), ("z", 3, 1)]
    assert contributors({"node_modules/ts/lib.js": 99, "node_modules/b/x": 1}) == [("node_modules/", 100, 2)]
    assert contributors({"p/w/dist/a": 5, "p/w/src/a": 4}) == [("p/w/dist/", 5, 1), ("p/w/src/a", 4, 1)]
    assert contributors({}) == []


async def test_every_agent_is_looked_for_before_the_first_is_paid(make, git_remote):
    svc = make(agents := Agents(write("a", "1")))
    project = await setup_project(svc, git_remote)
    sec = svc.db.active_agent(project.id, Role.security)
    await svc.save_agent(sec.model_copy(update={"active": False}))
    task = await step_until(svc, (await add(svc, project)).id)
    assert (task.state, task.blocked_step, task.cost_usd) == (TaskState.BLOCKED, Step.DEV, 0) and agents.requests == []
    assert "нет активного агента роли security" in task.blocked_reason
    await svc.save_agent(sec)
    await svc.retry_task(task.id)
    assert (await step_until(svc, task.id)).state == TaskState.HUMAN


async def test_a_secret_without_a_file_is_not_blamed_on_one(make, git_remote):
    svc = make(Agents(write("a", "1"), lambda n: [dict(category="secret", severity="high", title="t", scenario="s")]))
    _, task = await go(svc, git_remote)
    assert task.state == TaskState.BLOCKED and task.tainted
    assert "отзовите" in task.blocked_reason and "замечания задачи" in task.blocked_reason
    assert "добавьте" not in task.blocked_reason and "файл в исключения" not in task.blocked_reason


async def test_checks_share_one_budget(make, git_remote, monkeypatch):
    from agent_orchestrator.checks import runner

    monkeypatch.setattr(runner.run_checks, "__defaults__", (None, None, 1.5))
    svc = make(Agents(write("a", "1")))
    project = await setup_project(svc, git_remote, checks=["true", "sleep 20", "true"])
    task = await step_until(svc, (await add(svc, project)).id, states=(TaskState.CHECKS,))
    task = await svc.engine.run_one_step(task)
    assert (task.state, task.returns, task.crashes) == (TaskState.DEV, 1, 0)
    [f] = svc.db.list_findings(task.id)
    assert "check1" in f.title and "1.5 с" in f.scenario and "не запускались: check2" in f.scenario


async def test_a_protected_path_in_a_directory_that_is_no_text(make, git_remote):
    def dev(clone, n):
        where = os.fsencode(clone) + b"/d\xff"
        os.makedirs(where, exist_ok=True)
        with open(where + b"/conftest.py", "w") as f:
            f.write(f"{n}\n")

    svc = make(agents := Agents(dev))
    _, task = await go(svc, git_remote, protected_paths=["*conftest.py"], max_returns=2)
    assert task.state == TaskState.BLOCKED and task.blocked_reason == "лимит возвратов"
    assert {a.outcome for a in svc.db.list_attempts(task.id)} == {Outcome.ok, Outcome.fail}
    assert "d\\xff/conftest.py" in agents.prompts(Role.dev)[1]


async def test_a_task_that_hangs_in_recovery_does_not_stop_the_start(make, git_remote, monkeypatch, caplog):
    svc = make(Agents(write("a", "1")))
    project = await setup_project(svc, git_remote)
    ids = []
    for error in ("hang", "raise"):
        task = await step_until(svc, (await add(svc, project)).id, states=(TaskState.CHECKS,))
        ids.append(svc.db.start_attempt(task.id, Step.CHECKS, None).id)
    seen = []

    async def reset_to(project, task, sha):
        seen.append(task.id)
        if len(seen) == 1:
            await asyncio.sleep(60)
        raise OSError("boom")

    monkeypatch.setattr(svc.workspace, "reset_to", reset_to)
    svc.engine.recover_timeout_s = 0.2
    async with asyncio.timeout(5):
        await svc.engine.recover()
    assert len(seen) == 2 and svc.db.running_attempts() == []


async def test_a_binary_file_is_named_but_not_poured_into_the_prompt(make, git_remote):
    svc = make(agents := Agents(write("logo.png", b"\x89PNG\0" + b"\xff\0" * 50_000)))
    _, task = await go(svc, git_remote)
    assert task.state == TaskState.HUMAN
    for role in (Role.reviewer, Role.security):
        [prompt] = agents.prompts(role)
        assert "logo.png" in prompt and "100005 bytes" in prompt and "NOT SHOWN" in prompt and len(prompt) < 5000


# ---- a crash keeps the cost and tells what to do ----


@pytest.mark.parametrize("dev,told", [
    (write("a.txt", keys.GITHUB), "a.txt"),
    (lambda clone, n: subprocess.run(["git", "init", "-q", clone / "vendor/lib"], check=True), "vendor/lib"),
])
async def test_a_refused_tree_costs_money_and_the_next_attempt_knows_why(make, git_remote, dev, told):
    svc = make(agents := Agents(lambda clone, n: dev(clone, n) if n == 1 else write("ok.txt", "ok")(clone, n)))
    _, task = await go(svc, git_remote)
    first = svc.db.list_attempts(task.id)[0]
    assert (first.outcome, first.cost_usd) == (Outcome.crash, 1.0) and told in first.error
    assert told in agents.prompts(Role.dev)[1]
    assert task.state == TaskState.HUMAN and task.cost_usd == pytest.approx(2.2)


async def test_the_reason_names_the_last_error_and_the_way_out(make, git_remote):
    svc = make(Agents(write("tests/key.txt", keys.GITHUB)))
    _, task = await go(svc, git_remote)
    assert task.state == TaskState.BLOCKED and task.cost_usd == 3.0
    assert 'добавьте "tests/key.txt" в исключения проекта' in task.blocked_reason and keys.GITHUB not in task.blocked_reason


# ---- no network ----


async def test_a_lost_network_is_waited_out(make, git_remote, monkeypatch):
    svc = make(agents := Agents(write("a", "1")))
    online = False

    async def reachable():
        return online

    monkeypatch.setattr(executors, "claude_reachable", reachable)
    agents.error = "API Error: Unable to connect to API (ENOTFOUND)"
    project = await setup_project(svc, git_remote)
    heard = svc.bus.subscribe()
    task = await svc.engine.run_one_step(await add(svc, project))
    assert (await svc.get_task(task.id)).task.waiting_until is None
    for _ in range(5):
        task = await svc.engine.run_one_step(task)
        assert svc.db.next_runnable_task([*svc.engine._waiting]) is None
    assert (task.state, task.crashes) == (TaskState.DEV, 0)
    last = svc.db.list_attempts(task.id)[-1]
    assert "нет связи с api.anthropic.com" in last.error and "через 600 с" in last.error
    [listed], detail = await svc.list_tasks(), (await svc.get_task(task.id)).task
    for t in (listed, detail):
        assert "нет связи с api.anthropic.com" in t.waiting_reason
        assert timedelta(seconds=590) < t.waiting_until - utcnow() <= timedelta(seconds=600)
    assert "no network, next try" in render_tasks([listed.model_dump(mode="json")])
    assert [m.event for m in svc.db.pending_outbox(10)] == ["waiting"]
    told = []
    while not heard.empty:
        kind, data = await heard.get()
        if kind == TASK_CHANGED:
            told.append(data.waiting_until is not None)
    assert told[-1] and told.count(True) == 5 and False in told[-3:]  # cleared while an attempt runs
    online = True  # the agent's word alone does not make an attempt free
    task = await svc.engine.run_one_step(task)
    assert task.crashes == 1
    agents.error = None
    assert (await step_until(svc, task.id)).state == TaskState.HUMAN and svc.engine._waiting == {}
    assert (await svc.get_task(task.id)).task.waiting_until is None


async def test_an_unreachable_remote_is_no_crash_of_the_task(make, git_remote, monkeypatch):
    svc = make(Agents(write("a", "1")))
    project = await setup_project(svc, git_remote)
    svc.db.save_project(project.model_copy(update={"remote_url": "https://github.com/o/r"}))
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    task = await svc.engine.run_one_step(await add(svc, project))
    for _ in range(4):
        task = await svc.engine.run_one_step(task)
    assert (task.state, task.crashes) == (TaskState.DEV, 0) and "нет связи" in svc.db.list_attempts(task.id)[-1].error
    with pytest.raises(git.GitOffline):
        await svc.workspace.sync_mirror(svc.db.get_project(project.id))


# ---- saving ----


async def test_a_name_in_use_is_told_in_words(make, git_remote):
    svc = make(Agents(write("a", "1")))
    project = await setup_project(svc, git_remote)
    with pytest.raises(ApiError, match="проект с именем demo уже есть$") as e:
        await svc.save_project(project.model_copy(update={"id": None}), [])
    assert e.value.code == "validation_error"
    await svc.archive_project(project.id)
    with pytest.raises(ApiError, match="demo уже есть в архиве"):
        await svc.save_project(project.model_copy(update={"id": None}), [])
    agent = svc.db.active_agent(project.id, Role.dev)
    for save in (svc.save_agent(agent.model_copy(update={"timeout_s": 2**70})),
                 svc.save_project(project.model_copy(update={"max_returns": 2**70}), [])):
        with pytest.raises(ApiError, match="не сохранён: слишком большое число"):
            await save


async def test_a_project_may_not_mount_the_services_own_directories(make, git_remote):
    svc = make(Agents(write("a", "1")))
    svc.config.clone_root.mkdir(parents=True)
    with pytest.raises(ApiError) as e:
        await setup_project(svc, git_remote, sandbox_ro_paths=[str(svc.config.clone_root)])
    assert e.value.code == "validation_error"


async def test_a_secret_removed_in_a_later_round_is_still_a_leak(make, git_remote):
    """At the head README.md:1 is the old line again, but the commit that held the password would be published."""
    value = "correct horse battery"
    high = dict(category="injection", severity="high", title="t", scenario="s")

    def dev(clone, n):
        old = (clone / "README.md").read_text()
        write("README.md", f'pw = "{value}"\n{old}' if n == 1 else old.split("\n", 1)[1])(clone, n)

    svc = make(agents := Agents(dev, lambda n: [high] if n == 1 else [leak("README.md")]))
    _, task = await go(svc, git_remote)
    assert value in agents.prompts(Role.security)[1]
    assert task.state == TaskState.BLOCKED and task.tainted
    assert value not in "\n".join(svc.db._conn.iterdump())


async def test_an_old_line_named_in_a_changed_file_excuses_nothing(make, git_remote):
    svc = make(Agents(lambda clone, n: write("README.md", (clone / "README.md").read_text() + "pw = 1\n")(clone, n),
                      lambda n: [leak("README.md", 1)]))
    _, task = await go(svc, git_remote)
    assert task.state == TaskState.BLOCKED and task.tainted


async def test_the_branch_stays_one_commit_until_a_reviewer_has_read_it(make, git_remote):
    """The first smaller version fails the checks; the second must not be added up with it."""
    def dev(clone, n):
        write("a.csv", f"{n},b,c\n" * (5000 if n == 1 else 1500))(clone, n)
        write("ok", "no" if n == 2 else "yes")(clone, n)

    svc = make(agents := Agents(dev), review_max_bytes=20_000)
    _, task = await go(svc, git_remote, checks=["grep -q yes ok"])
    assert (task.state, task.returns, len(agents.prompts(Role.dev))) == (TaskState.HUMAN, 2, 3)
    assert len(await svc.workspace.branch_commits(svc.db.get_project(task.project_id), task, task.head_commit)) == 1
