from agent_orchestrator.models import OutboxMessage
from agent_orchestrator.notify.outbox import OutboxDispatcher
from tests.db.conftest import *  # noqa: F401,F403  (db, task fixtures)
from tests.fakes.notifier import FakeNotifier


async def test_sends_in_order_and_marks_sent(db, task):
    db.enqueue(task.id, "a", "one")
    db.enqueue(task.id, "b", "two")
    n = FakeNotifier()
    assert await OutboxDispatcher(db, lambda m: n).run_once() == 2
    assert n.sent == ["one", "two"]
    assert db.pending_outbox(10) == []
    assert await OutboxDispatcher(db, lambda m: n).run_once() == 0


async def test_failure_leaves_message_and_does_not_raise(db, task):
    db.enqueue(task.id, "a", "one")
    n = FakeNotifier(fail_times=1)
    d = OutboxDispatcher(db, lambda m: n)
    assert await d.run_once() == 0
    assert [m.text for m in db.pending_outbox(10)] == ["one"]
    assert await d.run_once() == 1
    assert n.sent == ["one"] and db.pending_outbox(10) == []


async def test_undeliverable_message_is_retired_not_rescanned_forever(db, task, caplog):
    db.enqueue(task.id, "a", "one")
    seen: list[OutboxMessage] = []

    def pick(m):
        seen.append(m)
        return None

    d = OutboxDispatcher(db, pick)
    with caplog.at_level("INFO"):
        assert await d.run_once() == 0
    assert len(seen) == 1 and db.pending_outbox(10) == []
    assert any("no channel" in r.getMessage() for r in caplog.records)
    assert await d.run_once() == 0 and len(seen) == 1  # not picked up again


async def test_stuck_rows_do_not_starve_later_ones(db, task):
    for i in range(120):
        db.enqueue(task.id, "stuck", f"stuck{i}")
    db.enqueue(task.id, "ok", "deliver me")
    n = FakeNotifier()
    d = OutboxDispatcher(db, lambda m: n if m.event == "ok" else None)
    assert await d.run_once() == 1
    assert n.sent == ["deliver me"]
    assert db.pending_outbox(500) == []
