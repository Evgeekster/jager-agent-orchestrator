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
        [Step.DEV, Step.CHECKS, Step.SECURITY, Step.PUBLISH],  # missing REVIEW
        [Step.DEV, Step.CHECKS, Step.REVIEW, Step.PUBLISH],  # missing SECURITY
        [Step.CHECKS, Step.DEV, Step.REVIEW, Step.SECURITY, Step.PUBLISH],  # wrong order
        [Step.DEV, Step.DEV, Step.CHECKS, Step.REVIEW, Step.SECURITY, Step.PUBLISH],  # duplicate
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


def test_attempt_sha_fields_default_none_and_roundtrip():
    from agent_orchestrator.models import Attempt

    a = Attempt(task_id=1, step=Step.DEV, number=1)
    assert a.base_sha is None and a.commit_sha is None
    b = Attempt(task_id=1, step=Step.DEV, number=1, base_sha="a" * 40, commit_sha="b" * 40)
    assert Attempt.model_validate_json(b.model_dump_json()) == b


def test_attribution_kind_values():
    from agent_orchestrator.models import AttributionKind

    assert {k.value for k in AttributionKind} == {"blame", "checked_commit", "preexisting", "unknown"}


def test_attribution_model_and_findingin_roundtrip():
    from agent_orchestrator.models import Attribution, AttributionKind, FindingIn, Severity

    at = Attribution(kind=AttributionKind.blame, commit="c" * 40, commit_subject="dev: x", attempt_id=7, snippet="x = 1")
    f = FindingIn(severity=Severity.high, scenario="s", title="t", detail="boom", attribution=at)
    assert FindingIn.model_validate_json(f.model_dump_json()) == f
    bare = FindingIn(severity=Severity.low, scenario="s", title="t")
    assert bare.detail is None and bare.attribution is None
    u = Attribution(kind=AttributionKind.unknown)
    assert u.commit is None and u.commit_subject is None and u.attempt_id is None and u.snippet is None


def test_detail_and_snippet_truncated():
    from agent_orchestrator.models import Attribution, AttributionKind, FindingIn, Severity

    f = FindingIn(severity=Severity.low, scenario="s", title="t", detail="d" * 5000)
    assert len(f.detail) == 4000
    ok = FindingIn(severity=Severity.low, scenario="s", title="t", detail="d" * 4000)
    assert ok.detail == "d" * 4000
    assert len(Attribution(kind=AttributionKind.blame, snippet="s" * 900).snippet) == 500


def test_finding_defaults_and_roundtrip():
    from agent_orchestrator.models import Attribution, AttributionKind, Finding, Severity

    f = Finding(severity=Severity.high, scenario="s", title="t", task_id=1, attempt_id=2)
    assert f.attribution == Attribution(kind=AttributionKind.unknown)
    g = Finding(
        severity=Severity.high, scenario="s", title="t", task_id=1, attempt_id=2,
        attribution=Attribution(kind=AttributionKind.blame, commit="a" * 40, attempt_id=1, snippet="x"),
    )
    assert Finding.model_validate_json(g.model_dump_json()) == g


def test_finding_from_findingin_dump_keeps_attribution():
    from agent_orchestrator.models import Attribution, AttributionKind, Finding, FindingIn, Severity

    at = Attribution(kind=AttributionKind.blame, commit="c" * 40, commit_subject="dev: x", attempt_id=7, snippet="x")
    fin = FindingIn(severity=Severity.high, scenario="s", title="t", detail="d", attribution=at)
    f = Finding(**fin.model_dump(), task_id=1, attempt_id=2)
    assert f.attribution == at and f.detail == "d"


def test_findingbase_ignores_forged_attribution():
    from agent_orchestrator.models import FindingBase

    fb = FindingBase.model_validate(
        {"severity": "high", "scenario": "s", "title": "t", "attribution": {"kind": "blame", "commit": "x"}}
    )
    assert not hasattr(fb, "attribution") and "attribution" not in fb.model_dump()
    assert FindingBase.model_validate_json(fb.model_dump_json()) == fb


def test_error_report_roundtrip():
    from agent_orchestrator.models import ErrorReport, FindingStatus, Role, Severity, Step

    e = ErrorReport(
        finding_id=1, severity=Severity.high, title="t", scenario="s", detail="d", file="a.py", line=3,
        snippet="x", attribution="blame", introduced_commit="a" * 40, commit_subject="dev: x",
        introduced_attempt_id=1, introduced_step=Step.DEV, introduced_attempt_number=2,
        introduced_agent_name="dev-1", introduced_agent_role=Role.dev, introduced_agent_model="m",
        attempt_id=5, attempt_step=Step.REVIEW, attempt_number=1, attempt_agent_name="rev",
        status=FindingStatus.open, task_id=9, task_title="T",
    )
    assert ErrorReport.model_validate_json(e.model_dump_json()) == e
    bare = ErrorReport(
        finding_id=1, severity=Severity.low, title="t", scenario="s", attempt_id=5, attempt_step=Step.CHECKS,
        attempt_number=1, status=FindingStatus.open, task_id=9, task_title="T",
    )
    assert bare.attribution == "unknown" and bare.introduced_commit is None and bare.introduced_agent_model is None


def test_history_models_roundtrip():
    from agent_orchestrator.models import (
        AttemptDetail, AttemptEvent, AttemptEventIn, CommitDetail, CommitFile, ErrorContext, ErrorReport, EventKind,
        FindingStatus, HistoryItem, HistoryKind, Outcome, ServiceStatus, Severity, StepResult, utcnow,
    )

    commit = CommitDetail(
        sha="a" * 40, parent="b" * 40, task_id=1, attempt_id=2, subject="s", agent_name="dev",
        files=[CommitFile(path="a.py", added=1, deleted=0), CommitFile(path="x.png", added=None, deleted=None)],
        diff="+x", created_at=utcnow(),
    )
    assert commit.diff_truncated is False
    result = StepResult(outcome=Outcome.ok, commit=commit, block_reason="r")
    assert StepResult.model_validate_json(result.model_dump_json()) == result
    assert StepResult(outcome=Outcome.ok).commit is None and StepResult(outcome=Outcome.ok).block_reason is None

    ev_in = AttemptEventIn(kind=EventKind.tool_use, tool="Edit", file="a.py", tool_use_id="t1", payload="{}")
    event = AttemptEvent(**ev_in.model_dump(), attempt_id=2, seq=1)
    err = ErrorReport(
        finding_id=1, severity=Severity.low, title="t", scenario="s", attempt_id=5, attempt_step=Step.SECURITY,
        attempt_number=1, status=FindingStatus.open, task_id=9, task_title="T", category="secret",
    )
    detail = AttemptDetail(id=2, task_id=1, step=Step.DEV, number=1, prompt="p", input_findings=[err])
    ctx = ErrorContext(error=err, found_by=detail, commit=commit, introduced_by=detail, file_events=[event],
                       events_recorded=True)
    assert ErrorContext.model_validate_json(ctx.model_dump_json()) == ctx
    item = HistoryItem(kind=HistoryKind.crash, ref="2", ts=utcnow(), project_id=1, task_id=1, task_title="T",
                       attempt_id=2, step=Step.DEV, title="boom")
    assert item.security is False and item.agent_name is None and item.attribution is None
    status = ServiceStatus(pid=1, version="0.1.0", protocol=2, started_at=utcnow(), env_path="/e")
    assert status.running_task_id is None and status.problems == [] and status.missing_tokens == []
