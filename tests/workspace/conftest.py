import subprocess
from pathlib import Path

import pytest

from agent_orchestrator.models import AgentSnapshot, Attempt, Project, Role, Step, Task
from agent_orchestrator.workspace.workspace import Workspace


@pytest.fixture
def project(git_remote: Path) -> Project:
    return Project(name="demo", repo="owner/demo", remote_url=str(git_remote))


@pytest.fixture
def task() -> Task:
    return Task(id=7, project_id=1, title="Добавить фичу", description="Описание", acceptance_criteria=["работает"])


@pytest.fixture
def snapshot() -> AgentSnapshot:
    return AgentSnapshot(
        name="dev-1", role=Role.dev, cli="claude", model="sonnet", prompt="p",
        allowed_tools=[], disallowed_tools=[], timeout_s=60,
    )


def make_attempt(attempt_id: int = 11, number: int = 1, step: Step = Step.DEV) -> Attempt:
    return Attempt(id=attempt_id, task_id=7, step=step, number=number)


@pytest.fixture
def workspace(config, sandbox) -> Workspace:
    return Workspace(config, sandbox)


@pytest.fixture
async def clone(workspace, project, task):
    info = await workspace.prepare_clone(project, task)
    task.base_commit = info.base_commit
    return info


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout
