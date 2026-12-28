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
    (ValueError("странно"), "странно", ""),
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


# ---- a stop announced by the service, a stop that is refused late ----

async def test_an_announced_stop_is_not_undone_but_a_new_service_is_noticed(paths, host):
    async with running(paths, launch=host.launch) as s:
        await until(lambda: s.state.link == Link.online)
        host.do(host.fake.bus.publish, p.SERVICE_STOPPING, {})
        await asyncio.sleep(0.1)
        await asyncio.to_thread(host.down)
        await until(lambda: s.state.link == Link.stopped)
        await asyncio.sleep(0.2)
        assert host.starts == 1 and not any(e.event == p.SERVICE_STOPPING for e in s.seen)
        await asyncio.to_thread(host.up)
        await until(lambda: s.state.link == Link.online)
        await asyncio.to_thread(host.down)  # this one crashed: it is started again
        await until(lambda: host.starts == 3 and s.state.link == Link.online)


async def test_a_service_that_refuses_unknown_events_still_gets_its_subscription(paths, host, monkeypatch):
    from typing import Literal

    from pydantic import BaseModel

    from agent_orchestrator.api import server

    class Subscribe(BaseModel):
        events: list[Literal["task_changed", "attempt_changed", "log"]] | None = None

    monkeypatch.setattr(server, "_Subscribe", Subscribe)
    async with running(paths, launch=host.launch) as s:
        await until(lambda: s.state.link == Link.online)
        await s.call(p.TASK_RETRY, task_id=3)
        await until(lambda: s.seen)


@pytest.mark.parametrize("mode,told", [(0o644, True), (0o640, True), (0o600, False)])
async def test_a_token_file_open_to_others_is_explained_in_plain_words(paths, mode, told):
    paths.env_file.parent.mkdir(parents=True)
    paths.env_file.write_text("AO_GITHUB_TOKEN=very-secret-value")
    paths.env_file.chmod(mode)

    async def launch(paths):
        raise LaunchError("сервис завершился с кодом 1", log_tail="журнал")

    async with running(paths, launch=launch) as s:
        await until(lambda: s.state.link == Link.failed)
        text = s.state.text
        assert "very-secret" not in str(s.state) and s.state.log_tail == "журнал"
        assert ("только у владельца" in text and "Свойства" in text and f"chmod 600 {paths.env_file}" in text) is told
        assert "кодом 1" in (s.state.detail if told else text)


async def test_the_service_still_going_down_is_not_taken_for_a_new_one(paths, host):
    async with running(paths, launch=host.launch) as s:
        await until(lambda: s.state.link == Link.online)
        await s.stop(force=True)
        await s._client.close()  # the connection goes first, the socket lives on
        await until(lambda: s.state.link == Link.stopped)
        await asyncio.sleep(0.2)
        assert s.state.link == Link.stopped
        await asyncio.to_thread(host.down)
        await asyncio.sleep(0.1)
        assert host.starts == 1 and s.state.link == Link.stopped


async def test_a_service_that_takes_ages_to_stop_is_shown_but_not_restarted(paths, host):
    now = [0.0]
    async with running(paths, launch=host.launch, clock=lambda: now[0]) as s:
        await until(lambda: s.state.link == Link.online)
        await s.stop(force=True)
        await s._client.close()
        await until(lambda: s.state.link == Link.stopped)
        now[0] += 1000
        await until(lambda: s.state.link == Link.online)  # it is there, whatever it was told
        await asyncio.to_thread(host.down)
        await until(lambda: s.state.link == Link.stopped)
        await asyncio.sleep(0.1)
        assert host.starts == 1


@pytest.fixture
def other_version(monkeypatch):
    monkeypatch.setattr(p, "hello_event", lambda v: p.Event(event=p.HELLO, data={"protocol": 1, "service_version": "0.0.9"}))


async def test_a_late_refusal_of_another_version_leaves_everything_as_it_was(paths, host, other_version, monkeypatch):
    real, calls = host.fake.stop_service, []

    async def stop_service(force):
        calls.append(force)
        await asyncio.sleep(0.3)  # longer than the loop's pause
        await real(force)

    monkeypatch.setattr(host.fake, "stop_service", stop_service)
    await asyncio.to_thread(host.up)
    async with running(paths, launch=must_not_launch) as s:
        await until(lambda: s.state.link == Link.mismatch)
        with pytest.raises(p.ApiError):
            await s.restart()
        assert s.state.link == Link.mismatch
        await s.stop(force=True)
        assert calls == [False, True] and host.fake.stopped.is_set()


async def test_another_version_that_never_answers_a_stop_is_given_up_on(paths, host, other_version, monkeypatch):
    from agent_orchestrator.app import session

    async def never(force):
        await asyncio.sleep(60)

    monkeypatch.setattr(session, "CALL_TIMEOUT_S", 0.2)
    monkeypatch.setattr(host.fake, "stop_service", never)
    await asyncio.to_thread(host.up)
    async with running(paths, launch=must_not_launch) as s:
        await until(lambda: s.state.link == Link.mismatch)
        with pytest.raises(TimeoutError):
            await s.stop()
        assert not s._stopped and s.state.link == Link.mismatch
