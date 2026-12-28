import asyncio
import threading
import time

import pytest

from agent_orchestrator.engine import recorder as r
from agent_orchestrator.history import SERVICE
from agent_orchestrator.models import AttemptEventIn, AttemptStatus, EventKind, Outcome, Role, Step, StepResult, TaskState

OK = StepResult(outcome=Outcome.ok)


def event(text):
    return AttemptEventIn(kind=EventKind.text, payload=text)


class Acting:
    """Records `count` actions, then does what `end` says."""

    def __init__(self, count=3, end=None):
        self.count, self.end, self.acted = count, end, asyncio.Event()

    async def execute(self, ctx):
        for i in range(self.count):
            await ctx.record_event(event(f"act {i}"))
        self.acted.set()
        if self.end == "raise":
            raise RuntimeError("boom")
        if self.end == "hang":
            await asyncio.sleep(3600)
        return OK


def payloads(db, attempt_id=1):
    return [e.payload for e in db.read_events(attempt_id, 0, 10_000)]


@pytest.fixture
def slow(db, monkeypatch):
    """The database needs a while for every batch; tells when a write begins."""
    real, writing = db.append_events, threading.Event()

    def append(attempt_id, events):
        writing.set()
        time.sleep(0.3)
        return real(attempt_id, events)

    monkeypatch.setattr(db, "append_events", append)
    return writing


@pytest.fixture
def never_by_timer(monkeypatch):
    monkeypatch.setattr(r.EventRecorder.__init__, "__defaults__", (3600.0,))


async def dev(engine, task):
    return await engine.run_one_step(await engine.run_one_step(task))


@pytest.mark.parametrize("end, outcome", [(None, Outcome.ok), ("raise", Outcome.crash), ("hang", Outcome.crash)])
async def test_the_tail_is_stored_before_the_attempt_is_finished(
    db, task, make_engine, monkeypatch, never_by_timer, end, outcome
):
    engine, *_ = make_engine({Step.DEV: Acting(end=end)}, agent_timeout_margin_s=-3599.7)  # agents have an hour
    db._conn.execute("UPDATE agents SET timeout_s=3600")
    at_finish = []
    real = db.finish_step
    monkeypatch.setattr(db, "finish_step", lambda *a: at_finish.append(payloads(db)) or real(*a))
    await dev(engine, task)
    assert at_finish == [["act 0", "act 1", "act 2"]]
    assert db.get_attempt(1).outcome == outcome


@pytest.mark.parametrize("how", ["stop", "shutdown"])
async def test_the_tail_is_stored_before_an_interrupt(db, task, make_engine, monkeypatch, never_by_timer, how):
    acting = Acting(end="hang")
    engine, *_ = make_engine({Step.DEV: acting})
    at_interrupt = []
    real = db.interrupt_attempt
    monkeypatch.setattr(db, "interrupt_attempt", lambda i: at_interrupt.append(payloads(db)) or real(i))
    step = asyncio.create_task(dev(engine, task))
    await acting.acted.wait()
    if how == "stop":
        await engine.stop_task(task.id)
        await step
    else:
        step.cancel()
        with pytest.raises(asyncio.CancelledError):
            await step
    assert at_interrupt == [["act 0", "act 1", "act 2"]]
    assert db.get_attempt(1).status == AttemptStatus.interrupted


async def test_actions_appear_while_the_step_runs(db, task, make_engine):
    acting = Acting(end="hang")
    engine, *_ = make_engine({Step.DEV: acting})
    step = asyncio.create_task(dev(engine, task))
    await acting.acted.wait()
    async with asyncio.timeout(5):
        while not payloads(db):
            await asyncio.sleep(0.02)
    assert not step.done()
    await engine.stop_task(task.id)
    await step
    assert payloads(db) == ["act 0", "act 1", "act 2"]


@pytest.mark.parametrize("how", ["stop", "shutdown"])
async def test_a_finished_step_stays_finished_when_cancelled_during_the_last_write(db, task, make_engine, slow, how):
    """The executor has already closed its findings: running the step again would not show them to the agent."""
    engine, *_ = make_engine({Step.DEV: Acting()})
    step = asyncio.create_task(dev(engine, task))
    await asyncio.to_thread(slow.wait, 5)
    if how == "stop":
        await engine.stop_task(task.id)
        await step
    else:
        step.cancel()
        await asyncio.sleep(0)
        step.cancel()
        with pytest.raises(asyncio.CancelledError):
            await step
    got = db.get_attempt(1)
    assert (got.status, got.outcome) == (AttemptStatus.finished, Outcome.ok)
    assert db.get_task(task.id).state == TaskState.CHECKS and engine.running is None
    assert payloads(db) == ["act 0", "act 1", "act 2"]


async def test_a_shutdown_while_a_stop_stores_the_tail(db, task, make_engine, slow):
    acting = Acting(end="hang")
    engine, *_ = make_engine({Step.DEV: acting})
    step = asyncio.create_task(dev(engine, task))
    await acting.acted.wait()
    stop = asyncio.create_task(engine.stop_task(task.id))
    await asyncio.to_thread(slow.wait, 5)
    step.cancel()
    with pytest.raises(asyncio.CancelledError):
        await step
    await stop
    assert db.get_attempt(1).status == AttemptStatus.interrupted and len(payloads(db)) == 3


async def test_a_slow_database_does_not_block_the_loop(db, task, slow):
    attempt = db.start_attempt(task.id, Step.DEV, None)
    gaps = []

    async def tick():
        while True:
            start = time.monotonic()
            await asyncio.sleep(0.005)
            gaps.append(time.monotonic() - start)

    ticker = asyncio.create_task(tick())
    rec = r.EventRecorder(db, attempt.id, interval=0.01)
    await rec.add(event("x"))
    await asyncio.sleep(0.1)
    await rec.add(event("y"))
    await rec.close()
    ticker.cancel()
    assert slow.is_set() and max(gaps) < 0.2 and payloads(db, attempt.id) == ["x", "y"]


@pytest.fixture
def attempt(db, task):
    return db.start_attempt(task.id, Step.DEV, None)


async def test_a_flood_waits_for_the_database(db, attempt, monkeypatch):
    monkeypatch.setattr(r, "BATCH_MAX_EVENTS", 10)
    sizes = []
    real = db.append_events
    monkeypatch.setattr(db, "append_events", lambda i, e: sizes.append(len(e)) or real(i, e))
    rec = r.EventRecorder(db, attempt.id, interval=3600)
    for i in range(95):
        await rec.add(event(str(i)))
        assert len(rec._pending) <= 10
    assert await rec.close() is False
    assert payloads(db, attempt.id) == [str(i) for i in range(95)] and max(sizes) <= 10


@pytest.mark.parametrize("closing", [False, True])
async def test_a_failed_write_leaves_a_note_and_no_error(db, attempt, monkeypatch, closing):
    real, failures = db.append_events, [OSError("disk")]

    def append(i, events):
        if failures:
            raise failures.pop()
        return real(i, events)

    monkeypatch.setattr(db, "append_events", append)
    rec = r.EventRecorder(db, attempt.id, interval=3600 if closing else 0.01)
    await rec.add(event("a"))
    await rec.add(event("b"))
    if not closing:
        await asyncio.sleep(0.1)
        await rec.add(event("c"))
    await rec.close()
    note, *rest = db.read_events(attempt.id, 0, 10)
    assert note.tool == SERVICE and "не записано действий: 2" in note.payload
    assert [e.payload for e in rest] == ([] if closing else ["c"])


async def test_a_dead_database_does_not_hang_the_close(db, attempt, monkeypatch):
    def append(i, events):
        raise OSError("disk")

    monkeypatch.setattr(db, "append_events", append)
    rec = r.EventRecorder(db, attempt.id)
    await rec.add(event("a"))
    async with asyncio.timeout(5):
        await rec.close()


async def test_recovery_says_that_the_last_actions_may_be_missing(db, task, project, make_engine):
    a = db.start_attempt(task.id, Step.DEV, db.active_agent(project.id, Role.dev))
    db.append_event(a.id, event("before"))
    engine, *_ = make_engine()
    await engine.recover()
    before, note = db.read_events(a.id, 0, 10)
    assert before.payload == "before" and note.tool == SERVICE and "внезапно" in note.payload
