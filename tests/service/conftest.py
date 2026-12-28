from __future__ import annotations

import pytest

from agent_orchestrator.models import Agent, Check, Config, Project, Role, TaskState
from agent_orchestrator.service.service import Service
from tests.fakes.githost import FakeGitHost
from tests.fakes.notifier import FakeNotifier
from tests.fakes.security import StubbedSecurityService

GITHUB_TOKEN = "ghp_secret_github_token_123"
TELEGRAM_TOKEN = "123456:secret-telegram-token"


@pytest.fixture
def cfg(config: Config, tmp_path_factory) -> Config:
    short = tmp_path_factory.mktemp("s")  # AF_UNIX paths are limited to ~108 bytes
    return config.model_copy(update={"socket_path": short / "api.sock", "poll_interval_s": 0.05})


@pytest.fixture
def tokens(monkeypatch):
    monkeypatch.setenv("AO_GITHUB_TOKEN", GITHUB_TOKEN)
    monkeypatch.setenv("AO_TELEGRAM_TOKEN", TELEGRAM_TOKEN)


@pytest.fixture
def githost() -> FakeGitHost:
    return FakeGitHost()


@pytest.fixture
def notifier() -> FakeNotifier:
    return FakeNotifier()


@pytest.fixture
def svc(cfg, sandbox, githost, notifier):
    s = StubbedSecurityService(cfg, sandbox=sandbox, githost_factory=lambda: githost, notifier_factory=lambda project: notifier)
    s.db.migrate()
    yield s
    s.db.close()


async def setup_project(svc: Service, git_remote, checks: list[str] | None = None, **kw) -> Project:
    project = await svc.save_project(
        Project(name="demo", repo="owner/demo", remote_url=str(git_remote), notify_channel="42", **kw),
        [Check(project_id=0, position=i, name=f"check{i}", command=c, timeout_s=30)
         for i, c in enumerate(checks if checks is not None else ["make test"])],
    )
    for name, role in (("dev-1", Role.dev), ("rev-1", Role.reviewer), ("sec-1", Role.security)):
        await svc.save_agent(Agent(
            project_id=project.id, name=name, role=role, model="sonnet", prompt="p",
            allowed_tools=["Read", "Edit"], timeout_s=60,
        ))
    return project


async def step_until(svc: Service, task_id: int, states=(TaskState.HUMAN, TaskState.BLOCKED), limit: int = 30):
    task = svc.db.get_task(task_id)
    for _ in range(limit):
        if task.state in states:
            return task
        task = await svc.engine.run_one_step(task)
    raise AssertionError(f"task still {task.state} after {limit} steps")
