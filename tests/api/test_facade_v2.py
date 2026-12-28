"""Protocol 2 through the real ApiServer/ApiClient against FakeService, and the facade contract itself."""
import asyncio
import inspect

import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import ApiClient, follow_log
from agent_orchestrator.api.server import ApiServer
from agent_orchestrator.models import (
    AttemptDetail, AttemptEvent, AttributionKind, CommitDetail, CommitRecord, ErrorContext, EventKind, HistoryItem,
    HistoryKind, ServiceStatus, Step, TaskState,
)
from agent_orchestrator.service.service import Service
from tests.fakes.fake_service import FakeService

NEW_METHODS = {
    "get_attempt", "read_events", "list_commits", "get_commit", "list_history", "error_context", "service_status",
    "stop_service",
}


@pytest.fixture
def fake():
    return FakeService()


@pytest.fixture
async def client(sock, fake):
    srv = ApiServer(sock, fake, fake.bus)
    await srv.start()
    async with ApiClient(sock) as c:
        yield c
    await srv.stop()


async def rejects(client, code, method, **params):
    with pytest.raises(p.ApiError) as e:
        await client.call(method, **params)
    assert e.value.code == code


# ---- the contract ----

def facade_methods():
    return {n: f for n, f in vars(p.ServiceFacade).items() if inspect.iscoroutinefunction(f)}


def test_facade_has_the_new_methods():
    assert NEW_METHODS <= set(facade_methods())


@pytest.mark.parametrize("impl", [Service, FakeService])
@pytest.mark.parametrize("name", sorted(facade_methods()))
def test_implementations_define_every_facade_method(impl, name):
    own = vars(impl).get(name)  # vars: a method inherited from the Protocol would silently return None
    assert own is not None, f"{impl.__name__} does not define {name}"
    want, got = (inspect.signature(f).parameters for f in (facade_methods()[name], own))
    assert [(k, v.default) for k, v in got.items()] == [(k, v.default) for k, v in want.items()]


async def assert_not_implemented(*calls):
    for call in calls:
        with pytest.raises(p.ApiError) as e:
            await call
        assert e.value.code == p.INTERNAL


async def test_history_methods_are_not_implemented_yet(svc):  # stream 3 deletes this test
    await assert_not_implemented(
        svc.get_attempt(1), svc.read_events(1, 0, 10), svc.list_commits(1), svc.get_commit("abcdef0"),
        svc.list_history(), svc.error_context(1))


async def test_service_control_is_not_implemented_yet(svc):  # stream 2 deletes this test
    await assert_not_implemented(svc.service_status(), svc.stop_service(False))


# ---- round trips ----

async def finding(fake, kind, step=None):
    for t in fake.tasks.values():
        for e in await fake.task_errors(t.id):
            if e.attribution == kind and (step is None or e.attempt_step == step):
                return e
    raise AssertionError(f"no {kind} finding")


async def test_attempt_get(client, fake):
    dev2 = fake.two_round_attempts[1]
    raw = await client.call(p.ATTEMPT_GET, attempt_id=dev2)
    got = AttemptDetail.model_validate(raw)
    assert got == await fake.get_attempt(dev2)
    assert got.step == Step.DEV and got.number == 2 and got.prompt and got.input_findings
    await rejects(client, p.NOT_FOUND, p.ATTEMPT_GET, attempt_id=9999)


async def test_attempt_events_paging_and_file_filter(client, fake):
    dev1 = fake.two_round_attempts[0]
    seen, seq = [], 0
    while (page := await client.call(p.ATTEMPT_EVENTS, attempt_id=dev1, from_seq=seq, limit=2))["events"]:
        seen += [AttemptEvent.model_validate(e) for e in page["events"]]
        seq = page["next_seq"]
    assert seen == fake.events[dev1] and [e.seq for e in seen] == list(range(1, len(seen) + 1))
    assert {e.kind for e in seen} == set(EventKind)
    only = (await client.call(p.ATTEMPT_EVENTS, attempt_id=dev1, file="api/vms.py"))["events"]
    assert only and len(only) < len(seen) and {e["file"] for e in only} == {"api/vms.py"}
    await rejects(client, p.NOT_FOUND, p.ATTEMPT_EVENTS, attempt_id=9999)
    await rejects(client, p.VALIDATION_ERROR, p.ATTEMPT_EVENTS, attempt_id=dev1, limit=p.EVENTS_READ_MAX_LIMIT + 1)


async def test_commits_and_a_two_megabyte_diff(client, fake):
    task_id = fake.two_round_task
    rows = (await client.call(p.COMMIT_LIST, task_id=task_id))["commits"]
    assert [CommitRecord.model_validate(r) for r in rows] and len(rows) == 2 and "diff" not in rows[0]
    got = CommitDetail.model_validate(await client.call(p.COMMIT_GET, sha=rows[0]["sha"][:7]))
    assert got.sha == rows[0]["sha"] and got.diff.startswith("diff --git")

    big = max(fake.commits.values(), key=lambda c: len(c.diff))
    assert len(big.diff.encode()) > 2_000_000 and big.diff_truncated
    assert '"' in big.diff and "ж" in big.diff and "\x1b" in big.diff  # worst cases for JSON escaping
    assert CommitDetail.model_validate(await client.call(p.COMMIT_GET, sha=big.sha)) == big
    assert await client.call(p.PROJECT_LIST)  # the connection is still in step

    await rejects(client, p.NOT_FOUND, p.COMMIT_LIST, task_id=9999)
    await rejects(client, p.NOT_FOUND, p.COMMIT_GET, sha="0" * 40)
    for bad in ("abc", "zzzzzzzz", "--output=x"):
        await rejects(client, p.VALIDATION_ERROR, p.COMMIT_GET, sha=bad)


async def test_history_pages_newest_first_and_survives_inserts(client, fake):
    full = [HistoryItem.model_validate(i) for i in (await client.call(p.HISTORY_LIST, limit=200))["items"]]
    assert {i.kind for i in full} == set(HistoryKind)
    assert [i.ts for i in full] == sorted((i.ts for i in full), reverse=True)
    paged, cursor = [], None
    while True:
        page = await client.call(p.HISTORY_LIST, cursor=cursor, limit=3)
        paged += [HistoryItem.model_validate(i) for i in page["items"]]
        if not paged[3:]:
            fake.add_crash(fake.two_round_task, "новый сбой")  # newer than the cursor: must not shift the pages
        if (cursor := page["next_cursor"]) is None:
            break
    assert paged == full


async def test_history_filters(client, fake):
    async def items(**kw):
        return (await client.call(p.HISTORY_LIST, limit=200, **kw))["items"]

    assert {i["project_id"] for i in await items(project_id=1)} == {1}
    assert {i["task_id"] for i in await items(task_id=fake.two_round_task)} == {fake.two_round_task}
    assert {i["kind"] for i in await items(kind="crash")} == {"crash"}
    security = await items(security=True)
    assert security and all(i["security"] for i in security)
    assert {i["step"] for i in security} == {"SECURITY", "DEV"}  # DEV: the scan before the commit found a secret
    assert not any(i["security"] for i in await items(security=False))
    by_dev = await items(agent="dev")
    assert by_dev and all(i["attribution"] in (None, "blame") for i in by_dev)  # nobody is blamed without proof
    await rejects(client, p.VALIDATION_ERROR, p.HISTORY_LIST, kind="nope")
    await rejects(client, p.VALIDATION_ERROR, p.HISTORY_LIST, cursor="garbage")


async def test_error_context_for_every_attribution(client, fake):
    blame = await finding(fake, AttributionKind.blame, Step.SECURITY)
    ctx = ErrorContext.model_validate(await client.call(p.ERROR_CONTEXT, finding_id=blame.finding_id))
    assert ctx.error == blame and ctx.found_by.id == blame.attempt_id
    assert ctx.commit.sha == blame.introduced_commit and blame.file in ctx.commit.diff
    assert ctx.introduced_by.number == 2 and ctx.introduced_by.prompt and ctx.events_recorded
    assert ctx.file_events and {e.file for e in ctx.file_events} == {blame.file}

    checked = await finding(fake, AttributionKind.checked_commit)
    ctx = ErrorContext.model_validate(await client.call(p.ERROR_CONTEXT, finding_id=checked.finding_id))
    assert ctx.commit is not None and ctx.introduced_by is not None
    for kind in (AttributionKind.preexisting, AttributionKind.unknown):
        e = await finding(fake, kind)
        ctx = ErrorContext.model_validate(await client.call(p.ERROR_CONTEXT, finding_id=e.finding_id))
        assert ctx.commit is None and ctx.introduced_by is None and not ctx.events_recorded
    await rejects(client, p.NOT_FOUND, p.ERROR_CONTEXT, finding_id=9999)


async def test_service_status_and_stop(client, fake):
    status = ServiceStatus.model_validate(await client.call(p.SERVICE_STATUS))
    assert status.protocol == p.PROTOCOL_VERSION == 2
    assert status.running_task_id == fake.two_round_task and status.running_attempt_id
    await rejects(client, p.INVALID_STATE, p.SERVICE_STOP)
    assert not fake.stopped.is_set()
    assert await client.call(p.SERVICE_STOP, force=True) == {}
    assert fake.stopped.is_set()


async def test_oversized_reply_is_an_error_not_a_disconnect(client, fake, monkeypatch):
    big = max(fake.commits.values(), key=lambda c: len(c.diff))
    monkeypatch.setattr(p, "MAX_REPLY_BYTES", 1_000_000)
    await rejects(client, p.INTERNAL, p.COMMIT_GET, sha=big.sha)
    assert await client.call(p.PROJECT_LIST)


# ---- FakeService itself ----

async def test_fake_seed_covers_what_the_app_shows(fake):
    assert len(await fake.list_projects()) == 2
    assert {t.state for t in await fake.list_tasks()} == set(TaskState)
    assert any(t.tainted for t in fake.tasks.values())
    kinds = {e.attribution for t in fake.tasks for e in await fake.task_errors(t)}
    assert kinds == set(AttributionKind)
    for c in fake.commits.values():  # every reference resolves
        attempt = await fake.get_attempt(c.attempt_id)
        assert attempt.commit_sha == c.sha and attempt.task_id == c.task_id
        assert attempt.agent_snapshot.name == c.agent_name


async def test_fake_task_control(client, fake):
    await client.call(p.SUBSCRIBE)
    task = (await client.call(p.TASK_ADD, project_id=1, title="T", description="d", acceptance_criteria=["a"]))["task"]
    assert task["state"] == "QUEUED"
    ev = await asyncio.wait_for(anext(client.events()), 5)
    assert ev.event == p.TASK_CHANGED and ev.data["id"] == task["id"]
    await rejects(client, p.VALIDATION_ERROR, p.TASK_ADD, project_id=1, title="T", description="d",
                  acceptance_criteria=[" "])
    running = fake.two_round_task
    assert (await client.call(p.TASK_STOP, task_id=running))["task"]["paused"]
    assert (await client.call(p.SERVICE_STATUS))["running_task_id"] is None
    assert not (await client.call(p.TASK_RESUME, task_id=running))["task"]["paused"]
    await rejects(client, p.INVALID_STATE, p.TASK_RESUME, task_id=running)
    tainted = next(t.id for t in fake.tasks.values() if t.tainted)
    await rejects(client, p.INVALID_STATE, p.TASK_STOP, task_id=tainted)
    t = (await client.call(p.TASK_RETRY, task_id=tainted))["task"]
    assert (t["state"], t["head_commit"], t["tainted"], t["blocked_reason"]) == ("DEV", None, False, None)
    await rejects(client, p.INVALID_STATE, p.TASK_RETRY, task_id=tainted)
    await rejects(client, p.NOT_FOUND, p.TASK_GET, task_id=9999)


async def test_fake_saves_projects_and_agents(client, fake):
    project = (await client.call(p.PROJECT_LIST))["projects"][0]
    project["max_returns"] = 7
    assert (await client.call(p.PROJECT_SAVE, project=project, checks=[]))["project"]["max_returns"] == 7
    project["enabled_steps"].remove("SECURITY")
    await rejects(client, p.VALIDATION_ERROR, p.PROJECT_SAVE, project=project, checks=[])
    agent = {"project_id": 1, "name": "dev-2", "role": "dev", "model": "m", "prompt": "p", "allowed_tools": []}
    await client.call(p.AGENT_SAVE, agent=agent)
    agents = (await client.call(p.AGENT_LIST, project_id=1))["agents"]
    assert [a["name"] for a in agents if a["role"] == "dev" and a["active"]] == ["dev-2"]


async def test_saved_checks_can_be_read_back(client, fake):
    project = (await client.call(p.PROJECT_LIST))["projects"][0]
    checks = [{"project_id": 0, "position": i, "name": n, "command": f"make {n}"} for i, n in enumerate(("a", "b"))]
    await client.call(p.PROJECT_SAVE, project=project, checks=checks)
    got = (await client.call(p.CHECK_LIST, project_id=project["id"]))["checks"]
    assert [(c["name"], c["command"]) for c in got] == [("a", "make a"), ("b", "make b")]
    await rejects(client, p.NOT_FOUND, p.CHECK_LIST, project_id=999)


async def test_fake_emits_a_live_log(client, sock, fake):
    attempt = fake.running_attempt().id
    have = (await fake.read_log(attempt, 0, 5000)).next_seq
    it = follow_log(sock, attempt, have)
    nxt = asyncio.ensure_future(anext(it))
    await asyncio.sleep(0.1)
    await fake.emit_log(3)
    got = [(await asyncio.wait_for(nxt, 5)).seq] + [(await asyncio.wait_for(anext(it), 5)).seq for _ in range(2)]
    assert got == [have, have + 1, have + 2]
    await it.aclose()


async def test_fake_module_serves_a_socket(tmp_path_factory):
    import sys
    from pathlib import Path

    path = tmp_path_factory.mktemp("s") / "fake.sock"
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "tests.fakes.fake_service", str(path), cwd=Path(__file__).parents[2])
    try:
        for _ in range(200):
            if path.exists():
                break
            await asyncio.sleep(0.05)
        async with ApiClient(path) as c:
            assert (await c.call(p.PROJECT_LIST))["projects"]
            await c.call(p.SERVICE_STOP, force=True)
        assert await asyncio.wait_for(proc.wait(), 10) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
