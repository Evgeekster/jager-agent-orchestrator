import asyncio

import pytest

from agent_orchestrator.db import Database
from agent_orchestrator.engine import Engine, EventBus
from agent_orchestrator.models import Agent, LogStream, Outcome, Project, Role, Step, StepResult, Task


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "state.db", redact=str)
    d.migrate()
    yield d
    d.close()


@pytest.fixture
def project(db):
    p = db.save_project(Project(name="demo", repo="r", remote_url="u"))
    for name, role in (("dev-1", Role.dev), ("rev-1", Role.reviewer), ("sec-1", Role.security)):
        db.save_agent(Agent(project_id=p.id, name=name, role=role, model="m", prompt="p", allowed_tools=["Read"]))
    return p


@pytest.fixture
def task(db, project):
    return db.add_task(Task(project_id=project.id, title="T", description="d", acceptance_criteria=["ok"]))


class Scripted:
    """Executor returning queued results (or raising queued exceptions); `ok` once the queue is empty."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []

    async def execute(self, ctx):
        self.calls.append(ctx)
        await ctx.log(LogStream.stdout, "line")
        item = self.script.pop(0) if self.script else StepResult(outcome=Outcome.ok)
        if isinstance(item, Exception):
            raise item
        return item


class Blocking:
    def __init__(self):
        self.started = asyncio.Event()

    async def execute(self, ctx):
        self.started.set()
        await asyncio.sleep(3600)


@pytest.fixture
def make_engine(db):
    def make(executors=None, **kw):
        ex = {s: Scripted() for s in Step}
        ex.update(executors or {})
        bus = EventBus()
        return Engine(db, ex, bus, **kw), ex, bus

    return make
