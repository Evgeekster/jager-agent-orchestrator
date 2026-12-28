"""The connection logic, without Qt."""
import asyncio
import contextlib

import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import ConnectionLost
from agent_orchestrator.app.session import Link, Session, raw_stop
from agent_orchestrator.launcher import LaunchError
from agent_orchestrator.models import EventKind

from .conftest import until


@contextlib.asynccontextmanager
async def running(paths, **kw):
    states, events = [], []
    s = Session(paths, on_state=states.append, on_event=events.append, retry_s=0.02, **kw)
    s.states, s.seen = states, events
    task = asyncio.create_task(s.run())
    try:
        yield s
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def must_not_launch(paths):
    raise AssertionError("must not launch")


async def test_starts_the_service_and_delivers_events(paths, host):
    async with running(paths, launch=host.launch) as s:
        await until(lambda: s.state.link == Link.online)
        assert host.starts == 1 and s.state.service_version == "0.1.0"
        await s.call(p.TASK_RETRY, task_id=3)
        await until(lambda: s.seen)
        assert s.seen[0].event == p.TASK_CHANGED and s.seen[0].data["id"] == 3


async def test_running_service_is_not_launched_again(paths, host):
    host.up()
    async with running(paths, launch=must_not_launch) as s:
        await until(lambda: s.state.link == Link.online)


async def test_explicit_socket_never_launches_and_reconnects(paths, host):
    async with running(paths, socket=host.socket, launch=must_not_launch) as s:
        await until(lambda: s.state.link == Link.offline)
        with pytest.raises(ConnectionLost):
            await s.call(p.PROJECT_LIST)
        await asyncio.to_thread(host.up)
        await until(lambda: s.state.link == Link.online)
        await asyncio.to_thread(host.down)
        await until(lambda: s.state.link == Link.offline)
        with pytest.raises(p.ApiError):
            await s.restart()


async def test_restarts_three_times_in_five_minutes_then_gives_up(paths, host):
    now = [0.0]
    async with running(paths, launch=host.launch, clock=lambda: now[0]) as s:
        for n in range(1, 5):  # the first start plus three restarts
            await until(lambda: host.starts == n and s.state.link == Link.online)
            now[0] += 10
            await asyncio.to_thread(host.down)
        await until(lambda: s.state.link == Link.failed)
        await asyncio.sleep(0.1)
        assert host.starts == 4
        s.start()  # the user's own request starts a new budget
        await until(lambda: s.state.link == Link.online)
        assert host.starts == 5


async def test_old_restarts_leave_the_budget(paths, host):
    now = [0.0]
    async with running(paths, launch=host.launch, clock=lambda: now[0]) as s:
        for n in range(1, 8):
            await until(lambda: host.starts == n and s.state.link == Link.online)
            now[0] += 150
            await asyncio.to_thread(host.down)


@pytest.mark.parametrize("error,text,tail", [
    (LaunchError("нет конфига", log_tail="строка журнала"), "нет конфига", "строка журнала"),
    (NotImplementedError("x"), "вручную", ""), (ValueError("странно"), "странно", ""),
])
async def test_launch_failure_is_shown_and_a_service_started_elsewhere_is_noticed(paths, host, error, text, tail):
    calls = []

    async def launch(paths):
        calls.append(1)
        raise error

    async with running(paths, launch=launch) as s:
        await until(lambda: s.state.link == Link.failed)
        assert text in s.state.text and s.state.log_tail == tail
        await asyncio.sleep(0.1)
        assert calls == [1]
        await asyncio.to_thread(host.up)
        await until(lambda: s.state.link == Link.online)


async def test_deliberate_stop_is_not_undone(paths, host):
    async with running(paths, launch=host.launch) as s:
        await until(lambda: s.state.link == Link.online)
        with pytest.raises(p.ApiError) as e:
            await s.stop()
        assert e.value.code == p.INVALID_STATE and s.state.link == Link.online
        await s.stop(force=True)
        await asyncio.to_thread(host.down)
        await until(lambda: s.state.link == Link.stopped)
        await asyncio.sleep(0.1)
        assert host.starts == 1
        s.start()
        await until(lambda: s.state.link == Link.online)
        assert host.starts == 2


async def test_refused_stop_does_not_disable_restarting(paths, host):
    async with running(paths, launch=host.launch) as s:
        await until(lambda: s.state.link == Link.online)
        with pytest.raises(p.ApiError):
            await s.stop()
        await asyncio.to_thread(host.down)
        await until(lambda: host.starts == 2)


async def test_restart_waits_for_the_old_service(paths, host):
    async with running(paths, launch=host.launch) as s:
        await until(lambda: s.state.link == Link.online)
        await s.restart(force=True)
        await asyncio.sleep(0.15)
        assert host.starts == 1  # still up: nothing to start yet
        await asyncio.to_thread(host.down)
        await until(lambda: host.starts == 2 and s.state.link == Link.online)


async def test_other_protocol_offers_a_restart(paths, host, monkeypatch):
    real = p.hello_event
    monkeypatch.setattr(p, "hello_event", lambda v: p.Event(event=p.HELLO, data={"protocol": 1, "service_version": "0.0.9"}))
    host.up()
    async with running(paths, launch=host.launch) as s:
        await until(lambda: s.state.link == Link.mismatch)
        assert s.state.service_version == "0.0.9"
        with pytest.raises(p.ApiError):
            await raw_stop(host.socket, False)
        await s.restart(force=True)
        assert host.fake.stopped.is_set()
        monkeypatch.setattr(p, "hello_event", real)
        await asyncio.to_thread(host.down)
        await until(lambda: s.state.link == Link.online)


async def test_log_resumes_without_gaps_or_repeats(paths, host):
    aid = host.fake.running_attempt().id
    got = []
    host.up()
    async with running(paths, socket=host.socket) as s:
        await until(lambda: s.state.link == Link.online)
        follow = asyncio.create_task(s.follow(aid, got.extend))
        for _ in range(3):
            await asyncio.to_thread(host.run, host.fake.emit_log(200))
            await asyncio.to_thread(host.down)
            await asyncio.to_thread(host.run, host.fake.emit_log(50))
            await asyncio.to_thread(host.up)
        total = len(host.fake.logs[aid])
        await until(lambda: len(got) >= total)
        assert [x.seq for x in got] == list(range(1, total + 1))
        await until(lambda: s.state.link == Link.online)
        await s.call(p.TASK_STOP, task_id=1)
        await asyncio.wait_for(follow, 5)  # ends with the attempt


async def test_last_events_finds_the_end(paths, host):
    fake = host.fake
    async with running(paths, launch=host.launch) as s:
        await until(lambda: s.state.link == Link.online)
        for extra in (0, 1, 700):
            for i in range(extra):
                fake._event(1, EventKind.text, f"e{i}")
            found = await s.last_events(1, 5)
            assert [e.seq for e in found] == [e.seq for e in fake.events[1]][-5:]
        assert await s.last_events(2, 5) == []  # CHECKS records no events


async def test_a_stop_that_times_out_is_reported_and_leaves_restarting_on(paths, host, monkeypatch):
    from agent_orchestrator.app import session

    async def hang(force):
        await asyncio.sleep(0.5)

    async with running(paths, launch=host.launch) as s:
        await until(lambda: s.state.link == Link.online)
        monkeypatch.setattr(host.fake, "stop_service", hang)
        monkeypatch.setattr(session, "CALL_TIMEOUT_S", 0.1)
        with pytest.raises(TimeoutError):
            await s.stop(force=True)
        await asyncio.to_thread(host.down)
        await until(lambda: host.starts == 2 and s.state.link == Link.online)
