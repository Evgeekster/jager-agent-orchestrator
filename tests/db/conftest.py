import pytest

from agent_orchestrator.db import Database
from agent_orchestrator.models import Agent, Project, Role, Task


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "state.db", redact=str)
    d.migrate()
    yield d
    d.close()


@pytest.fixture
def project(db):
    return db.save_project(Project(name="demo", repo="r", remote_url="u"))


def make_agent(project_id, name="dev-1", role=Role.dev, **kw):
    return Agent(project_id=project_id, name=name, role=role, model="m", prompt="p", allowed_tools=["Read"], **kw)


@pytest.fixture
def agent(db, project):
    return db.save_agent(make_agent(project.id))


@pytest.fixture
def task(db, project):
    return db.add_task(Task(project_id=project.id, title="Сделать X", description="d", acceptance_criteria=["ok"]))
