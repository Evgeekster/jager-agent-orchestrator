import asyncio

import pytest

from agent_orchestrator.api.protocol import ApiError
from agent_orchestrator.engine import EventBus, SubscriberOverflow
from agent_orchestrator.models import (
    AttemptStatus,
    Finding,
    FindingIn,
    Outcome,
    Role,
    Severity,
    Step,
    StepResult,
    TaskState,
)

from .conftest import Blocking, Scripted

OK = StepResult(outcome=Outcome.ok)


def fail_result():
    return StepResult(
        outcome=Outcome.fail,
        findings=[FindingIn(severity=Severity.high, scenario="s", title="t")],
    )


async def drive(engine, db, task_id, limit=50):
    for _ in range(limit):
        t = db.get_task(task_id)
        if t.paused or t.state in (TaskState.HUMAN, TaskState.BLOCKED):
            return t
        await engine.run_one_step(t)
    raise AssertionError("did not settle")


async def test_happy_path_to_human(db, task, make_engine):
    engine, ex, _ = make_engine({
        Step.DEV: Scripted(StepResult(outcome=Outcome.ok, head_commit="abc")),
        Step.PUBLISH: Scripted(StepResult(outcome=Outcome.ok, pr_url="http://pr/1", head_commit="abc")),
    })
    t = await engine.run_one_step(task)
    assert t.state == TaskState.DEV
    assert db.list_attempts(task.id) == []  # QUEUED -> first step is a pure state change
    states = []
    while t.state != TaskState.HUMAN:
        t = await engine.run_one_step(t)
        states.append(t.state)
    assert states == [TaskState.CHECKS, TaskState.REVIEW, TaskState.SECURITY, TaskState.PUBLISH, TaskState.HUMAN]
    assert t.pr_url == "http://pr/1" and t.head_commit == "abc"
    atts = db.list_attempts(task.id)
    assert [a.step for a in atts] == [Step.DEV, Step.CHECKS, Step.REVIEW, Step.SECURITY, Step.PUBLISH]
    assert atts[0].agent_snapshot.name == "dev-1" and atts[1].agent_id is None
    assert [m.event for m in db.pending_outbox(10)] == ["pr_ready"]


async def test_executor_context(db, task, make_engine):
    engine, ex, _ = make_engine()
    t = await engine.run_one_step(task)
    await engine.run_one_step(t)
    ctx = ex[Step.DEV].calls[0]
    assert ctx.project.id == task.project_id and ctx.agent.name == "dev-1" and ctx.attempt.number == 1
    assert ctx.findings == [] and ctx.checks == []
    assert db.read_log(ctx.attempt.id, 0, 10)[0].text == "line"


async def test_review_fail_returns_to_dev_and_fourth_return_blocks(db, task, make_engine):
    engine, ex, _ = make_engine({Step.REVIEW: Scripted(*[fail_result() for _ in range(4)])})
    t = await drive(engine, db, task.id)
    assert t.state == TaskState.BLOCKED and t.returns == 4
    assert t.blocked_step == Step.DEV
    revs = [a for a in db.list_attempts(task.id) if a.step == Step.REVIEW]
    assert len(revs) == 4
    # DEV sees open findings from the previous review
    assert [f.title for f in ex[Step.DEV].calls[1].findings] == ["t"]


async def test_exception_is_crash_and_third_blocks(db, task, make_engine):
    engine, _, _ = make_engine({Step.DEV: Scripted(*[RuntimeError("boom")] * 3)})
    t = await engine.run_one_step(task)
    t = await engine.run_one_step(t)
    assert (t.state, t.crashes) == (TaskState.DEV, 1)
    att = db.list_attempts(task.id)[0]
    assert att.outcome == Outcome.crash and "boom" in att.error and att.summary == ""
    t = await engine.run_one_step(t)
    t = await engine.run_one_step(t)
    assert t.state == TaskState.BLOCKED and t.blocked_step == Step.DEV


async def test_timeout_is_crash(db, task, make_engine):
    engine, _, _ = make_engine({Step.CHECKS: Blocking()}, agentless_timeout_s=0.05)
    t = await engine.run_one_step(task)
    t = await engine.run_one_step(t)  # DEV ok
    t = await engine.run_one_step(t)  # CHECKS times out
    assert (t.state, t.crashes) == (TaskState.CHECKS, 1)
    assert "таймаут" in db.list_attempts(task.id)[-1].error


async def test_agent_timeout_uses_agent_setting(db, project, task, make_engine):
    agent = db.active_agent(project.id, __import__("agent_orchestrator.models", fromlist=["Role"]).Role.dev)
    db.save_agent(agent.model_copy(update={"timeout_s": 0}))
    engine, _, _ = make_engine({Step.DEV: Blocking()}, agent_timeout_margin_s=0)
    t = await engine.run_one_step(task)
    t = await engine.run_one_step(t)
    assert t.crashes == 1 and "таймаут" in db.list_attempts(task.id)[0].error


async def test_missing_agent_blocks_at_once(db, project, task, make_engine):
    from agent_orchestrator.models import Role

    db.save_agent(db.active_agent(project.id, Role.dev).model_copy(update={"active": False}))
    engine, ex, _ = make_engine()
    t = await engine.run_one_step(task)
    t = await engine.run_one_step(t)
    assert t.state == TaskState.BLOCKED and t.blocked_step == Step.DEV and t.crashes == 0 and ex[Step.DEV].calls == []
    assert "нет активного агента роли dev" in t.blocked_reason
    assert db.list_attempts(task.id)[0].error == "нет активного агента роли dev"


async def test_stop_cancels_running_step_and_resume_reruns(db, task, make_engine):
    blocking = Blocking()
    engine, ex, _ = make_engine({Step.DEV: blocking})
    t = await engine.run_one_step(task)
    runner = asyncio.create_task(engine.run_one_step(t))
    await blocking.started.wait()
    stopped = await engine.stop_task(task.id)
    assert stopped.paused and stopped.state == TaskState.DEV
    assert (stopped.returns, stopped.crashes) == (0, 0)
    result = await runner
    assert result.paused
    att = db.list_attempts(task.id)[0]
    assert att.status == AttemptStatus.interrupted and att.outcome is None
    assert db.next_runnable_task() is None

    resumed = await engine.resume_task(task.id)
    assert not resumed.paused
    engine.executors[Step.DEV] = Scripted()
    t = await engine.run_one_step(db.next_runnable_task())
    assert t.state == TaskState.CHECKS
    assert [a.number for a in db.list_attempts(task.id)] == [1, 2]


async def test_stop_idle_task_and_invalid_states(db, task, make_engine):
    engine, _, _ = make_engine()
    stopped = await engine.stop_task(task.id)
    assert stopped.paused
    with pytest.raises(ApiError) as e:
        await engine.retry_task(task.id)
    assert e.value.code == "invalid_state"
    await engine.resume_task(task.id)
    with pytest.raises(ApiError) as e:
        await engine.resume_task(task.id)
    assert e.value.code == "invalid_state"
    with pytest.raises(ApiError) as e:
        await engine.stop_task(999)
    assert e.value.code == "not_found"
    db.update_task(task.id, state=TaskState.HUMAN)
    with pytest.raises(ApiError) as e:
        await engine.stop_task(task.id)
    assert e.value.code == "invalid_state"


async def test_retry_blocked_resets_counters(db, task, make_engine):
    engine, _, _ = make_engine({Step.REVIEW: Scripted(*[fail_result() for _ in range(4)])})
    t = await drive(engine, db, task.id)
    assert t.state == TaskState.BLOCKED
    t = await engine.retry_task(task.id)
    assert (t.state, t.returns, t.crashes, t.paused) == (TaskState.DEV, 0, 0, False)
    assert t.blocked_reason is None and t.blocked_step is None
    assert db.next_runnable_task().id == task.id


async def test_security_fail_returns_to_dev(db, task, make_engine):
    engine, ex, _ = make_engine({Step.SECURITY: Scripted(fail_result())})
    t = await drive(engine, db, task.id)
    assert t.state == TaskState.HUMAN and t.returns == 1
    steps = [a.step for a in db.list_attempts(task.id)]
    round_ = [Step.DEV, Step.CHECKS, Step.REVIEW, Step.SECURITY]
    assert steps == [*round_, *round_, Step.PUBLISH]
    assert ex[Step.SECURITY].calls[0].agent.name == "sec-1"


async def test_security_without_executor_is_a_crash_not_a_skip(db, task, make_engine):
    engine, ex, _ = make_engine()
    del ex[Step.SECURITY]
    t = await drive(engine, db, task.id)
    assert t.state == TaskState.BLOCKED and t.blocked_step == Step.SECURITY and ex[Step.PUBLISH].calls == []
    assert db.list_attempts(task.id)[-1].error == "нет исполнителя шага SECURITY"


async def test_block_reason_blocks_and_tainted_retry_restarts_from_base(db, task, make_engine):
    class Taints:
        async def execute(self, ctx):
            db.update_task(ctx.task.id, tainted=True)
            return StepResult(outcome=Outcome.fail, block_reason="секрет в коммите")

    engine, _, _ = make_engine({
        Step.DEV: Scripted(StepResult(outcome=Outcome.ok, head_commit="abc")), Step.SECURITY: Taints(),
    })
    t = await drive(engine, db, task.id)
    assert (t.state, t.blocked_reason, t.returns) == (TaskState.BLOCKED, "секрет в коммите", 0)
    assert t.tainted and t.head_commit == "abc"
    t = await engine.retry_task(task.id)
    assert (t.state, t.head_commit, t.tainted) == (TaskState.DEV, None, False)


async def test_context_has_history_callbacks(db, task, make_engine):
    from agent_orchestrator.models import AttemptEventIn, EventKind

    engine, ex, _ = make_engine()
    t = await engine.run_one_step(task)
    await engine.run_one_step(t)
    ctx = ex[Step.DEV].calls[0]
    assert await ctx.record_event(AttemptEventIn(kind=EventKind.text, payload="x")) is None
    assert ctx.record_prompt("prompt", [1]) is None


async def test_recover_interrupts_running_attempts(db, task, make_engine):
    seen = []
    engine, _, bus = make_engine(on_recover=lambda t: seen.append(t.id))
    db.update_task(task.id, state=TaskState.DEV)
    att = db.start_attempt(task.id, Step.DEV, None)
    sub = bus.subscribe()
    await engine.recover()
    assert db.get_attempt(att.id).status == AttemptStatus.interrupted
    assert db.get_task(task.id).state == TaskState.DEV
    assert seen == [task.id]
    assert [(await sub.get())[0] for _ in range(2)] == ["attempt_changed", "task_changed"]
    t = await engine.run_one_step(db.next_runnable_task())
    assert t.state == TaskState.CHECKS
    assert [a.number for a in db.list_attempts(task.id)] == [1, 2]


async def test_async_on_recover_hook(db, task, make_engine):
    seen = []

    async def hook(t):
        seen.append(t.id)

    engine, _, _ = make_engine(on_recover=hook)
    db.update_task(task.id, state=TaskState.DEV)
    db.start_attempt(task.id, Step.DEV, None)
    await engine.recover()
    assert seen == [task.id]


async def test_events_published(db, task, make_engine):
    engine, _, bus = make_engine()
    sub = bus.subscribe()
    t = await engine.run_one_step(task)
    await engine.run_one_step(t)
    events = []
    while not sub._queue.empty():
        events.append(await sub.get())
    assert [e for e, _ in events] == [
        "task_changed",  # QUEUED -> DEV
        "attempt_changed",  # started
        "log",
        "attempt_changed",  # finished
        "task_changed",
    ]
    assert events[2][1].text == "line"
    assert events[3][1].status == AttemptStatus.finished
    assert events[4][1].state == TaskState.CHECKS


async def test_slow_subscriber_dropped_without_stalling(db, task, make_engine):
    bus = EventBus(queue_size=5)
    engine, ex, _ = make_engine()
    engine.bus = bus
    slow, fast = bus.subscribe(), bus.subscribe()
    t = task
    for _ in range(3):
        t = await engine.run_one_step(t)
        while not fast._queue.empty():
            await fast.get()
    assert t.state == TaskState.REVIEW
    assert slow.overflowed
    with pytest.raises(SubscriberOverflow):
        await slow.get()
    assert not fast.overflowed


async def test_run_forever_processes_and_stops(db, task, make_engine):
    engine, _, _ = make_engine(poll_interval=0.01)
    stop = asyncio.Event()
    loop = asyncio.create_task(engine.run_forever(stop))
    for _ in range(200):
        if db.get_task(task.id).state == TaskState.HUMAN:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(loop, 2)
    assert db.get_task(task.id).state == TaskState.HUMAN


async def test_cancelling_engine_interrupts_attempt(db, task, make_engine):
    blocking = Blocking()
    engine, _, _ = make_engine({Step.DEV: blocking}, poll_interval=0.01)
    loop = asyncio.create_task(engine.run_forever(asyncio.Event()))
    await asyncio.wait_for(blocking.started.wait(), 2)
    loop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loop
    assert db.list_attempts(task.id)[0].status == AttemptStatus.interrupted
    assert db.get_task(task.id).state == TaskState.DEV


def _running(db, task_id):
    return [a for a in db.list_attempts(task_id) if a.status == AttemptStatus.running]


async def test_pre_executor_db_failure_closes_attempt_as_crash(db, task, make_engine, monkeypatch):
    engine, ex, _ = make_engine()
    t = await engine.run_one_step(task)

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "list_checks", boom)
    for i in range(3):
        t = await engine.run_one_step(db.get_task(task.id))
        assert _running(db, task.id) == []
        assert len(db.list_attempts(task.id)) == i + 1
    assert t.state == TaskState.BLOCKED and t.blocked_step == Step.DEV
    assert ex[Step.DEV].calls == []


async def test_finish_step_failure_interrupts_attempt_and_does_not_accumulate(db, task, make_engine, monkeypatch):
    engine, _, _ = make_engine()
    t = await engine.run_one_step(task)

    def boom(*a, **k):
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db, "finish_step", boom)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            await engine.run_one_step(db.get_task(task.id))
        assert _running(db, task.id) == []
    assert [a.status for a in db.list_attempts(task.id)] == [AttemptStatus.interrupted] * 3
    assert db.get_task(task.id).state == TaskState.DEV


# ---- final review ----

async def test_only_dev_moves_the_head_and_a_different_head_elsewhere_is_a_crash(db, task, make_engine):
    engine, ex, _ = make_engine({
        Step.DEV: Scripted(StepResult(outcome=Outcome.ok, head_commit="reviewed")),
        Step.PUBLISH: Scripted(StepResult(outcome=Outcome.ok, pr_url="http://pr/1", head_commit="other")),
    })
    t = await engine.run_one_step(task)
    while t.state != TaskState.PUBLISH:
        t = await engine.run_one_step(t)
    t = await engine.run_one_step(t)
    att = db.list_attempts(task.id)[-1]
    assert att.step == Step.PUBLISH and att.outcome == Outcome.crash and "other" in att.error
    assert t.state == TaskState.PUBLISH and t.head_commit == "reviewed" and t.pr_url is None



async def test_engine_step_timeout_leaves_the_runner_a_margin(db, project, task, make_engine):
    agent = db.active_agent(project.id, Role.dev)
    db.save_agent(agent.model_copy(update={"timeout_s": 1}))

    class Slow:
        async def execute(self, ctx):
            await asyncio.sleep(1.3)  # past the agent timeout: the runner, not the engine, reports it
            return StepResult(outcome=Outcome.ok)

    engine, _, _ = make_engine({Step.DEV: Slow()})
    t = await engine.run_one_step(task)
    await engine.run_one_step(t)
    assert db.list_attempts(task.id)[0].outcome == Outcome.ok
