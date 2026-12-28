import asyncio
import os
import socket
import stat

import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import ApiClient, ProtocolMismatch, follow_log
from agent_orchestrator.api.server import ApiServer
from agent_orchestrator.models import Attempt, AttemptStatus, Step, TaskState

from .fakes import SECRET, log_line, make_task

pytestmark = pytest.mark.asyncio


async def raw_connect(sock):
    r, w = await asyncio.open_unix_connection(sock, limit=4 * p.MAX_REQUEST_BYTES)
    hello = p.decode(await r.readline())
    return r, w, hello


async def close(w):
    w.close()
    await w.wait_closed()


async def raw_call(r, w, payload: bytes):
    w.write(payload)
    await w.drain()
    return p.decode(await asyncio.wait_for(r.readline(), 5))


async def test_hello_on_connect(server, sock):
    r, w, hello = await raw_connect(sock)
    assert isinstance(hello, p.Event) and hello.event == "hello"
    assert hello.data["protocol"] == p.PROTOCOL_VERSION
    await close(w)


async def test_socket_mode_and_stale_file(sock, facade, bus):
    sock.write_bytes(b"")  # a stale non-socket file is refused, not clobbered
    with pytest.raises(RuntimeError):
        await ApiServer(sock, facade, bus).start()
    sock.unlink()
    first = ApiServer(sock, facade, bus)
    await first.start()
    assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
    first._server.close()  # simulate a crash: the socket file stays behind, nobody listens
    second = ApiServer(sock, facade, bus)
    await second.start()
    async with ApiClient(sock) as c:
        assert (await c.call(p.PROJECT_LIST))["projects"][0]["name"] == "demo"
    await second.stop()
    await first.stop()


async def test_refuses_to_replace_live_server(server, sock, facade, bus):
    with pytest.raises(RuntimeError, match="сервис уже запущен"):
        await ApiServer(sock, facade, bus).start()
    async with ApiClient(sock) as c:  # the running server was not disturbed
        assert await c.call(p.PROJECT_LIST)


async def test_socket_never_wider_than_660(sock, facade, bus, monkeypatch):
    modes = []
    real_chmod = os.chmod

    def spy(path, mode, *a, **kw):
        modes.append(stat.S_IMODE(os.stat(path).st_mode))  # mode right before our chmod
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(os, "chmod", spy)
    old = os.umask(0o022)
    try:
        srv = ApiServer(sock, facade, bus)
        await srv.start()
        assert os.umask(old) == 0o022  # umask restored
    finally:
        os.umask(old)
    assert modes and modes[0] & 0o077 == 0 and modes[0] & ~0o600 == 0
    assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
    await srv.stop()


async def test_call_after_peer_closes_raises(tmp_path_factory):
    path = tmp_path_factory.mktemp("s") / "h.sock"
    writers = []

    async def peer(_, w):
        w.write(p.encode(p.hello_event("x")))
        await w.drain()
        w.write_eof()  # half-close: we stop sending, but the client socket stays writable
        writers.append(w)

    srv = await asyncio.start_unix_server(peer, path=str(path))
    c = ApiClient(path)
    await c.connect()
    await asyncio.sleep(0.1)
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(c.call(p.PROJECT_LIST), 2)
    await c.close()
    for w in writers:
        w.close()
    srv.close()
    await srv.wait_closed()


async def test_version_mismatch(tmp_path_factory):
    path = tmp_path_factory.mktemp("s") / "old.sock"

    async def old(_, w):
        w.write(p.encode(p.Event(event="hello", data={"protocol": 999, "service_version": "x"})))
        await w.drain()
        w.close()

    srv = await asyncio.start_unix_server(old, path=str(path))
    with pytest.raises(ProtocolMismatch):
        await ApiClient(path).connect()
    srv.close()
    await srv.wait_closed()


@pytest.mark.parametrize("method,params,call", [
    (p.PROJECT_LIST, {}, "list_projects"),
    (p.PROJECT_ARCHIVE, {"project_id": 1}, "archive_project"),
    (p.CHECK_LIST, {"project_id": 1}, "list_checks"),
    (p.AGENT_LIST, {"project_id": 1}, "list_agents"),
    (p.TASK_LIST, {"state": "DEV"}, "list_tasks"),
    (p.TASK_GET, {"task_id": 3}, "get_task"),
    (p.TASK_ADD, {"project_id": 1, "title": "t", "description": "d", "acceptance_criteria": ["a"]}, "add_task"),
    (p.TASK_STOP, {"task_id": 3}, "stop_task"),
    (p.TASK_RESUME, {"task_id": 3}, "resume_task"),
    (p.TASK_RETRY, {"task_id": 3}, "retry_task"),
    (p.TASK_ERRORS, {"task_id": 3}, "task_errors"),
    (p.LOG_READ, {"attempt_id": 7}, "read_log"),
])
async def test_method_routes_to_facade(server, sock, facade, method, params, call):
    async with ApiClient(sock) as c:
        await c.call(method, **params)
    assert [x[0] for x in facade.calls] == [call]


async def test_save_methods_and_results(server, sock, facade):
    async with ApiClient(sock) as c:
        proj = {"name": "demo2", "repo": "o/r", "remote_url": "u"}
        chk = {"project_id": 0, "position": 0, "name": "t", "command": "make test"}
        r = await c.call(p.PROJECT_SAVE, project=proj, checks=[chk])
        assert r["project"]["id"] == 1 and r["project"]["name"] == "demo2"
        agent = {"project_id": 1, "name": "d", "role": "dev", "model": "m", "prompt": "x", "allowed_tools": ["Read"]}
        assert (await c.call(p.AGENT_SAVE, agent=agent))["agent"]["name"] == "d"
        tasks = await c.call(p.TASK_LIST, state="DEV")
        assert tasks["tasks"][0]["state"] == "DEV"
    saved_project, saved_checks = facade.calls[0][1]
    assert saved_project.name == "demo2" and saved_checks[0].command == "make test"
    assert facade.calls[2][1] == (None, TaskState.DEV)


async def test_task_errors_result_shape(server, sock):
    async with ApiClient(sock) as c:
        r = await c.call(p.TASK_ERRORS, task_id=1)
    e = r["errors"][0]
    assert r["omitted"] == 0
    assert e["introduced_commit"] == "abcdef1234567" and e["introduced_agent_role"] == "dev"


async def test_error_codes(server, sock, facade):
    async with ApiClient(sock) as c:
        with pytest.raises(p.ApiError) as ei:
            await c.call(p.TASK_GET, task_id=404)
        assert ei.value.code == p.NOT_FOUND
        with pytest.raises(p.ApiError) as ei:
            await c.call(p.TASK_RETRY, task_id=409)
        assert ei.value.code == p.INVALID_STATE
        with pytest.raises(p.ApiError) as ei:
            await c.call(p.TASK_GET, task_id="x")
        assert ei.value.code == p.VALIDATION_ERROR
        with pytest.raises(p.ApiError) as ei:
            await c.call(p.LOG_READ, attempt_id=1, limit=10**6)
        assert ei.value.code == p.VALIDATION_ERROR
        with pytest.raises(p.ApiError) as ei:
            await c.call("nope.nothing")
        assert ei.value.code == p.UNKNOWN_METHOD
        facade.fail_with = RuntimeError(f"boom {SECRET}")
        with pytest.raises(p.ApiError) as ei:
            await c.call(p.PROJECT_LIST)
        assert ei.value.code == p.INTERNAL and SECRET not in ei.value.message
        facade.fail_with = None
        assert await c.call(p.PROJECT_LIST)  # connection survives all of the above


async def test_malformed_input(server, sock):
    r, w, _ = await raw_connect(sock)
    for bad in (b"not json\n", b"[1,2]\n", b'{"id": "x", "method": "task.list"}\n', b'{"foo": 1}\n'):
        resp = await raw_call(r, w, bad)
        assert isinstance(resp, p.Response) and resp.id is None
        assert resp.error is not None and resp.error.code == p.BAD_REQUEST
    ok = await raw_call(r, w, p.encode(p.Request(id=5, method=p.PROJECT_LIST)))
    assert ok.id == 5 and ok.error is None
    await close(w)


async def test_oversized_line_closes_connection(server, sock):
    r, w, _ = await raw_connect(sock)
    w.write(b"x" * (p.MAX_REQUEST_BYTES + 10) + b"\n")
    await w.drain()
    resp = p.decode(await asyncio.wait_for(r.readline(), 5))
    assert resp.error.code == p.BAD_REQUEST
    assert await asyncio.wait_for(r.readline(), 5) == b""
    await close(w)


async def test_subscribe_streams_serialized_events(server, sock, bus):
    async with ApiClient(sock) as c:
        await c.call(p.SUBSCRIBE)
        bus.publish(p.TASK_CHANGED, make_task(4))
        bus.publish(p.LOG, log_line(1))
        it = c.events()
        e1, e2 = await asyncio.wait_for(anext(it), 5), await asyncio.wait_for(anext(it), 5)
    assert (e1.event, e1.data["id"], e1.data["state"]) == ("task_changed", 4, "QUEUED")
    assert (e2.event, e2.data["seq"], e2.data["text"]) == ("log", 1, "line 1")


async def test_slow_subscriber_disconnected_others_keep_working(server, sock, bus):
    slow_r, slow_w, _ = await raw_connect(sock)
    await raw_call(slow_r, slow_w, p.encode(p.Request(id=1, method=p.SUBSCRIBE)))
    async with ApiClient(sock) as healthy:
        await healthy.call(p.SUBSCRIBE)
        big = "x" * 100_000
        for i in range(400):  # the slow client never reads: socket buffer fills, queue overflows
            bus.publish(p.LOG, log_line(i).model_copy(update={"text": big}))
            await asyncio.sleep(0.001)  # lets the healthy client keep up
        await asyncio.sleep(0.3)
        assert await healthy.call(p.PROJECT_LIST)
        # the slow connection gets closed: reading drains what was buffered, then EOF/reset
        async def drain_until_closed():
            try:
                while await slow_r.read(1 << 20):
                    pass
            except ConnectionError:
                pass
        await asyncio.wait_for(drain_until_closed(), 5)
    slow_w.close()


async def start_server(sock, facade, bus):
    srv = ApiServer(sock, facade, bus)
    await srv.start()
    return srv


async def test_follow_log_reconnect_no_gaps_or_duplicates(sock, facade):
    bus = EventBus_()
    facade.log_lines = [log_line(i) for i in range(1, 4)]
    srv = await start_server(sock, facade, bus)
    got: list[int] = []
    it = follow_log(sock, 7, 1, reconnect_delay=0.02, page_size=2)
    for _ in range(3):
        got.append((await asyncio.wait_for(anext(it), 5)).seq)
    # live lines, then a forced restart while lines 6..8 are produced meanwhile
    for i in (4, 5):
        facade.log_lines.append(log_line(i))
        bus.publish(p.LOG, log_line(i))
    for _ in range(2):
        got.append((await asyncio.wait_for(anext(it), 5)).seq)
    await srv.stop()
    facade.log_lines += [log_line(i) for i in (6, 7, 8)]
    nxt = asyncio.create_task(anext(it))
    await asyncio.sleep(0.1)  # client is retrying against a dead socket
    srv = await start_server(sock, facade, bus)
    got.append((await asyncio.wait_for(nxt, 5)).seq)
    for _ in range(2):
        got.append((await asyncio.wait_for(anext(it), 5)).seq)
    bus.publish(p.LOG, log_line(9))  # live again after the reconnect
    facade.log_lines.append(log_line(9))
    got.append((await asyncio.wait_for(anext(it), 5)).seq)
    await it.aclose()
    await srv.stop()
    assert got == list(range(1, 10))


async def test_follow_log_ends_when_attempt_finishes(server, sock, facade, bus):
    facade.log_lines = [log_line(1)]
    it = follow_log(sock, 7, 1)
    assert (await asyncio.wait_for(anext(it), 5)).seq == 1
    facade.log_lines.append(log_line(2))  # never delivered live, only through the final history read
    done = Attempt(id=7, task_id=1, step=Step.DEV, number=1, status=AttemptStatus.finished)
    nxt = asyncio.create_task(anext(it))
    await asyncio.sleep(0.05)
    bus.publish(p.ATTEMPT_CHANGED, done)
    assert (await asyncio.wait_for(nxt, 5)).seq == 2
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(it), 5)


def EventBus_():
    from agent_orchestrator.engine.events import EventBus
    return EventBus(queue_size=100)


async def test_follow_log_ends_if_attempt_already_finished(server, sock, facade):
    facade.log_lines = [log_line(1), log_line(2)]
    facade.attempt_status = AttemptStatus.finished
    async def collect():
        return [ln.seq async for ln in follow_log(sock, 7, 1)]

    got = await asyncio.wait_for(collect(), 5)
    assert got == [1, 2]


async def test_follow_log_ends_after_attempt_finished_while_disconnected(sock, facade):
    bus = EventBus_()
    facade.log_lines = [log_line(1)]
    srv = await start_server(sock, facade, bus)
    it = follow_log(sock, 7, 1, reconnect_delay=0.02)
    assert (await asyncio.wait_for(anext(it), 5)).seq == 1
    nxt = asyncio.create_task(anext(it))
    await asyncio.sleep(0.05)
    await srv.stop()
    facade.log_lines.append(log_line(2))
    facade.attempt_status = AttemptStatus.finished
    await asyncio.sleep(0.1)
    srv = await start_server(sock, facade, bus)
    assert (await asyncio.wait_for(nxt, 5)).seq == 2
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(it), 5)
    await srv.stop()


async def test_subscribe_honours_the_event_filter(server, sock, bus):
    async with ApiClient(sock) as c:
        assert await c.call(p.SUBSCRIBE, events=[p.LOG]) == {"subscribed": [p.LOG]}
        bus.publish(p.TASK_CHANGED, make_task(4))
        bus.publish(p.LOG, log_line(1))
        ev = await asyncio.wait_for(anext(c.events()), 5)
        assert ev.event == p.LOG
        assert (await c.call(p.SUBSCRIBE))["subscribed"] == sorted(
            [p.TASK_CHANGED, p.ATTEMPT_CHANGED, p.LOG, p.SERVICE_STOPPING])
        bus.publish(p.TASK_CHANGED, make_task(5))
        ev = await asyncio.wait_for(anext(c.events()), 5)
        assert ev.event == p.TASK_CHANGED and ev.data["id"] == 5


async def test_subscribe_rejects_unknown_events(server, sock):
    async with ApiClient(sock) as c:
        with pytest.raises(p.ApiError) as e:
            await c.call(p.SUBSCRIBE, events=["nope"])
    assert e.value.code == p.VALIDATION_ERROR


@pytest.mark.parametrize("ticks", range(8))
async def test_stop_does_not_hang_on_a_connection_being_accepted(sock, facade, bus, ticks):
    """A client may connect at any moment of stop(): sweep the event loop turns between accept and handler."""
    srv = ApiServer(sock, facade, bus)
    await srv.start()
    client = socket.socket(socket.AF_UNIX)
    try:
        client.connect(str(sock))  # completes in the listen backlog, before the loop accepts it
        for _ in range(ticks):
            await asyncio.sleep(0)
        await asyncio.wait_for(srv.stop(), 2)
    finally:
        client.close()
    assert not sock.exists()


async def test_announcing_a_stop_is_bounded_and_reaches_late_subscribers(server, sock):
    import time

    deaf_r, deaf_w = await asyncio.open_unix_connection(str(sock), limit=1024)
    deaf_w.write(p.encode(p.Request(id=1, method=p.SUBSCRIBE)))
    await asyncio.sleep(0.05)
    for w in list(server._writers):
        w.write(b"x" * 5_000_000)  # it never reads: the buffer stays full
    started = time.monotonic()
    await server.announce_stop()
    assert time.monotonic() - started < 2
    r, w = await asyncio.open_unix_connection(str(sock))
    await r.readline()
    w.write(p.encode(p.Request(id=1, method=p.SUBSCRIBE, params={"events": [p.SERVICE_STOPPING]})))
    await r.readline()
    assert p.decode(await asyncio.wait_for(r.readline(), 2)) == p.Event(event=p.SERVICE_STOPPING)
    deaf_w.close()
    w.close()
