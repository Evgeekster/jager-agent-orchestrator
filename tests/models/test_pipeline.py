import pytest

from agent_orchestrator.models import (
    DEFAULT_MAX_RETURNS,
    MANDATORY_STEPS,
    MAX_CRASH_RETRIES,
    RETURNABLE_STEPS,
    STAGE1_STEPS,
    STEP_ORDER,
    FindingIn,
    Outcome,
    Severity,
    Step,
    Task,
    TaskState,
    decide,
    first_step,
    next_state,
    retry_blocked,
)

FULL = list(STEP_ORDER)


def make_task(step: Step, **kw) -> Task:
    data = dict(
        project_id=1,
        title="t",
        description="d",
        acceptance_criteria=["a"],
        state=TaskState(step.value),
    )
    data.update(kw)
    return Task(**data)


def test_constants():
    assert STAGE1_STEPS == [Step.DEV, Step.CHECKS, Step.REVIEW, Step.SECURITY, Step.PUBLISH]
    assert MANDATORY_STEPS == set(STAGE1_STEPS)
    assert RETURNABLE_STEPS == {Step.CHECKS, Step.REVIEW, Step.SECURITY, Step.QA}
    assert MAX_CRASH_RETRIES == 2
    assert DEFAULT_MAX_RETURNS == 3


def test_first_step_and_next_state():
    assert first_step(STAGE1_STEPS) == TaskState.DEV
    assert first_step(FULL) == TaskState.TESTS
    assert next_state(Step.DEV, STAGE1_STEPS) == TaskState.CHECKS
    assert next_state(Step.DEV, FULL) == TaskState.CHECKS
    assert next_state(Step.REVIEW, STAGE1_STEPS) == TaskState.SECURITY
    assert next_state(Step.SECURITY, STAGE1_STEPS) == TaskState.PUBLISH
    assert next_state(Step.REVIEW, FULL) == TaskState.SECURITY
    assert next_state(Step.SECURITY, FULL) == TaskState.QA
    assert next_state(Step.PUBLISH, FULL) == TaskState.HUMAN


@pytest.mark.parametrize("enabled", [STAGE1_STEPS, FULL], ids=["stage1", "full"])
@pytest.mark.parametrize("step", STEP_ORDER)
@pytest.mark.parametrize("outcome", list(Outcome))
def test_every_pair(step, outcome, enabled):
    if step not in enabled:
        pytest.skip("step not enabled")
    task = make_task(step, returns=1, crashes=1)
    t = decide(task, step, outcome, enabled, 3)
    if outcome == Outcome.ok:
        assert t.new_state == next_state(step, enabled)
        assert (t.returns, t.crashes) == (1, 0)
        assert t.events == (["pr_ready"] if step == Step.PUBLISH else [])
    elif outcome == Outcome.fail and step in RETURNABLE_STEPS:
        assert t.new_state == TaskState.DEV
        assert (t.returns, t.crashes) == (2, 0)
        assert t.events == []
    else:  # crash, or fail on a non-returnable step
        assert t.new_state == TaskState(step.value)
        assert (t.returns, t.crashes) == (1, 2)
        assert t.events == []


def test_fail_non_returnable_equals_crash():
    for step in (Step.DEV, Step.TESTS, Step.PUBLISH):
        task = make_task(step, crashes=2)
        assert decide(task, step, Outcome.fail, FULL, 3) == decide(
            task, step, Outcome.crash, FULL, 3
        )


def test_returns_limit():
    t3 = decide(make_task(Step.REVIEW, returns=2), Step.REVIEW, Outcome.fail, STAGE1_STEPS, 3)
    assert t3.new_state == TaskState.DEV and t3.returns == 3
    t4 = decide(make_task(Step.REVIEW, returns=3), Step.REVIEW, Outcome.fail, STAGE1_STEPS, 3)
    assert t4.new_state == TaskState.BLOCKED
    assert t4.blocked_reason == "лимит возвратов"
    assert t4.blocked_step == Step.DEV
    assert t4.events == ["blocked"]


def test_crash_limit():
    t2 = decide(make_task(Step.CHECKS, crashes=1), Step.CHECKS, Outcome.crash, STAGE1_STEPS, 3)
    assert t2.new_state == TaskState.CHECKS and t2.crashes == 2
    t3 = decide(make_task(Step.CHECKS, crashes=2), Step.CHECKS, Outcome.crash, STAGE1_STEPS, 3)
    assert t3.new_state == TaskState.BLOCKED
    assert t3.blocked_reason == "сбой шага CHECKS 3 раза подряд"
    assert t3.blocked_step == Step.CHECKS
    assert t3.events == ["blocked"]


def test_ok_resets_crashes():
    t = decide(make_task(Step.DEV, crashes=2), Step.DEV, Outcome.ok, STAGE1_STEPS, 3)
    assert t.crashes == 0 and t.new_state == TaskState.CHECKS


def test_critical_finding_event():
    crit = FindingIn(severity=Severity.critical, scenario="s", title="t")
    low = FindingIn(severity=Severity.low, scenario="s", title="t")
    t = decide(make_task(Step.REVIEW), Step.REVIEW, Outcome.fail, STAGE1_STEPS, 3, [low, crit])
    assert "critical_finding" in t.events
    t = decide(make_task(Step.REVIEW), Step.REVIEW, Outcome.fail, STAGE1_STEPS, 3, [low])
    assert "critical_finding" not in t.events
    t = decide(make_task(Step.REVIEW, returns=3), Step.REVIEW, Outcome.fail, STAGE1_STEPS, 3, [crit])
    assert t.events == ["blocked", "critical_finding"]


def test_state_mismatch_raises():
    with pytest.raises(ValueError):
        decide(make_task(Step.DEV), Step.CHECKS, Outcome.ok, STAGE1_STEPS, 3)


def test_retry_blocked():
    task = make_task(
        Step.DEV,
        state=TaskState.BLOCKED,
        returns=3,
        crashes=2,
        blocked_reason="x",
        blocked_step=Step.CHECKS,
    )
    t = retry_blocked(task)
    assert t.new_state == TaskState.CHECKS
    assert (t.returns, t.crashes) == (0, 0)
    assert t.blocked_reason is None and t.blocked_step is None
    assert t.events == []


def test_retry_of_a_tainted_task_restarts_at_dev():
    task = make_task(Step.DEV, state=TaskState.BLOCKED, blocked_step=Step.PUBLISH, tainted=True)
    assert retry_blocked(task).new_state == TaskState.DEV


@pytest.mark.parametrize("outcome", list(Outcome))
def test_block_reason_blocks_at_once(outcome):
    crit = FindingIn(severity=Severity.critical, scenario="s", title="t", category="secret")
    task = make_task(Step.SECURITY, returns=1, crashes=1)
    t = decide(task, Step.SECURITY, outcome, STAGE1_STEPS, 3, [crit], block_reason="секрет в коммите")
    assert (t.new_state, t.blocked_reason, t.blocked_step) == (TaskState.BLOCKED, "секрет в коммите", Step.DEV)
    assert t.events == ["blocked", "critical_finding"]
    assert (t.returns, t.crashes) == (1, 1)  # neither a return nor a crash is counted


def test_retry_blocked_requires_blocked():
    with pytest.raises(ValueError):
        retry_blocked(make_task(Step.DEV))


def test_severity_role_helpers():
    from agent_orchestrator.models import Role

    assert Severity.critical.blocking and Severity.high.blocking
    assert not Severity.medium.blocking and not Severity.low.blocking
    assert Role.reviewer.read_only and Role.security.read_only
    assert not Role.dev.read_only
