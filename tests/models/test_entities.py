import pytest
from pydantic import ValidationError

from agent_orchestrator.models import (
    STAGE1_STEPS,
    Agent,
    AgentSnapshot,
    Project,
    Role,
    Step,
    Task,
)


def proj(**kw):
    return Project(name="demo", repo="o/n", remote_url="u", **kw)


def test_project_defaults():
    p = proj()
    assert p.enabled_steps == STAGE1_STEPS and p.base_branch == "main" and p.max_returns == 3


def test_project_full_steps_ok():
    proj(enabled_steps=list(Step))


@pytest.mark.parametrize(
    "steps",
    [
        [Step.DEV, Step.CHECKS, Step.PUBLISH],  # missing REVIEW
        [Step.CHECKS, Step.DEV, Step.REVIEW, Step.PUBLISH],  # wrong order
        [Step.DEV, Step.DEV, Step.CHECKS, Step.REVIEW, Step.PUBLISH],  # duplicate
    ],
)
def test_project_bad_steps(steps):
    with pytest.raises(ValidationError):
        proj(enabled_steps=steps)


def test_project_bad_name():
    with pytest.raises(ValidationError):
        Project(name="Bad_Name", repo="r", remote_url="u")


def test_task_needs_criteria():
    with pytest.raises(ValidationError):
        Task(project_id=1, title="t", description="d", acceptance_criteria=[])


def test_snapshot_from_agent():
    a = Agent(
        id=5, project_id=1, name="dev", role=Role.dev, model="m", prompt="p", allowed_tools=["Read"]
    )
    s = AgentSnapshot.from_agent(a)
    assert s.name == "dev" and s.cli == "claude" and s.timeout_s == 1800
    assert not hasattr(s, "id")


def test_datetimes_must_be_aware_and_become_utc():
    from datetime import UTC, datetime, timedelta, timezone

    from agent_orchestrator.models import Attempt, LogLine, OutboxMessage

    naive = datetime(2026, 1, 1)
    with pytest.raises(ValidationError):
        Task(project_id=1, title="t", description="d", acceptance_criteria=["a"], created_at=naive)
    with pytest.raises(ValidationError):
        Attempt(task_id=1, step=Step.DEV, number=1, started_at=naive)
    with pytest.raises(ValidationError):
        Attempt(task_id=1, step=Step.DEV, number=1, finished_at=naive)
    with pytest.raises(ValidationError):
        LogLine(attempt_id=1, seq=1, stream="stdout", text="x", ts=naive)
    with pytest.raises(ValidationError):
        OutboxMessage(event="e", text="t", sent_at=naive)
    plus3 = datetime(2026, 1, 1, 3, tzinfo=timezone(timedelta(hours=3)))
    m = OutboxMessage(event="e", text="t", created_at=plus3)
    assert m.created_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert m.created_at.utcoffset() == timedelta(0)
