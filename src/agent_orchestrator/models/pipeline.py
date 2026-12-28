"""Pipeline constants and the pure transition decision table."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from .entities import FindingIn, Outcome, Severity, Step, Task, TaskState, Transition

STEP_ORDER: list[Step] = [Step.TESTS, Step.DEV, Step.CHECKS, Step.REVIEW, Step.SECURITY, Step.QA, Step.PUBLISH]
MANDATORY_STEPS: set[Step] = {Step.DEV, Step.CHECKS, Step.REVIEW, Step.SECURITY, Step.PUBLISH}
STAGE1_STEPS: list[Step] = [Step.DEV, Step.CHECKS, Step.REVIEW, Step.SECURITY, Step.PUBLISH]
OPTIONAL_STEPS: set[Step] = {Step.TESTS, Step.QA}
RETURNABLE_STEPS: set[Step] = {Step.CHECKS, Step.REVIEW, Step.SECURITY, Step.QA}
MAX_CRASH_RETRIES = 2
DEFAULT_MAX_RETURNS = 3


def first_step(enabled: Iterable[Step]) -> TaskState:
    enabled = set(enabled)
    for s in STEP_ORDER:
        if s in enabled:
            return TaskState(s.value)
    raise ValueError("no enabled steps")


def next_state(step: Step, enabled: Iterable[Step]) -> TaskState:
    if step == Step.PUBLISH:
        return TaskState.HUMAN
    enabled = set(enabled)
    for s in STEP_ORDER[STEP_ORDER.index(step) + 1 :]:
        if s in enabled:
            return TaskState(s.value)
    return TaskState.HUMAN


def decide(
    task: Task,
    step: Step,
    outcome: Outcome,
    enabled_steps: Iterable[Step],
    max_returns: int,
    findings: Sequence[FindingIn] = (),
    block_reason: str | None = None,
) -> Transition:
    """`block_reason` overrides the outcome: BLOCKED at once, the counters stay as they were."""
    if task.state.value != step.value:
        raise ValueError(f"task state {task.state} does not match step {step}")

    if outcome == Outcome.fail and step not in RETURNABLE_STEPS:
        outcome = Outcome.crash  # DEV/TESTS/PUBLISH cannot produce findings

    t = Transition(new_state=TaskState(step.value), returns=task.returns, crashes=task.crashes)

    if block_reason is not None:
        t.new_state = TaskState.BLOCKED
        t.blocked_reason = block_reason
        t.blocked_step = Step.DEV
        t.events.append("blocked")
    elif outcome == Outcome.ok:
        t.new_state = next_state(step, enabled_steps)
        t.crashes = 0
        if t.new_state == TaskState.HUMAN:
            t.events.append("pr_ready")
    elif outcome == Outcome.fail:
        t.returns = task.returns + 1
        t.crashes = 0
        if t.returns > max_returns:
            t.new_state = TaskState.BLOCKED
            t.blocked_reason = "лимит возвратов"
            t.blocked_step = Step.DEV
            t.events.append("blocked")
        else:
            t.new_state = TaskState.DEV
    else:  # crash
        t.crashes = task.crashes + 1
        if t.crashes > MAX_CRASH_RETRIES:
            t.new_state = TaskState.BLOCKED
            t.blocked_reason = f"сбой шага {step.value} {MAX_CRASH_RETRIES + 1} раза подряд"
            t.blocked_step = step
            t.events.append("blocked")

    if any(f.severity == Severity.critical for f in findings):
        t.events.append("critical_finding")
    return t


def retry_blocked(task: Task) -> Transition:
    """A tainted task always restarts at DEV; the caller also drops its head commit and the mark."""
    if task.state != TaskState.BLOCKED or task.blocked_step is None:
        raise ValueError("task is not blocked")
    step = Step.DEV if task.tainted else task.blocked_step
    return Transition(new_state=TaskState(step.value), returns=0, crashes=0)
