"""History methods of the real Service, through the real socket."""
import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import ApiClient
from agent_orchestrator.db import history as h
from agent_orchestrator.models import (
    AttemptEventIn, AttributionKind, CommitRecord, ErrorContext, EventKind, HistoryKind, Project, Step,
)
from tests.db.test_history_queries import FILE, World, finding


@pytest.fixture
def w(svc):
    return World(svc.db, svc.db.save_project(Project(name="demo", repo="r", remote_url="u")))


@pytest.fixture
async def client(svc):
    await svc.api.start()
    async with ApiClient(svc.config.socket_path) as c:
        yield c
    await svc.api.stop()


async def rejects(client, code, method, **params):
    with pytest.raises(p.ApiError) as e:
        await client.call(method, **params)
    assert e.value.code == code


async def test_every_history_method(client, w):
    dev = w.dev(text="жёлтый")
    (fid,) = w.find(finding(kind=AttributionKind.blame, by=dev))
    sha = f"{dev:040x}"
    w.db._conn.execute("UPDATE commits SET sha='abcdef0' || substr(sha, 8)")
    sha = "abcdef0" + sha[7:]
    assert (await client.call(p.ATTEMPT_GET, attempt_id=dev))["prompt"] == f"prompt {dev}"
    page = await client.call(p.ATTEMPT_EVENTS, attempt_id=dev, limit=2)
    assert [e["seq"] for e in page["events"]] == [1, 2] and page["next_seq"] == 3
    assert (await client.call(p.ATTEMPT_EVENTS, attempt_id=dev, from_seq=4)) == {"events": [], "next_seq": 4}
    assert len((await client.call(p.ATTEMPT_EVENTS, attempt_id=dev, file=FILE))["events"]) == 1
    (row,) = (await client.call(p.COMMIT_LIST, task_id=w.task.id))["commits"]
    assert CommitRecord.model_validate(row).sha == sha and "diff" not in row
    assert (await client.call(p.COMMIT_GET, sha=sha[:7]))["diff"] == f"diff of {dev}"
    page = await client.call(p.HISTORY_LIST, limit=1)
    assert page["items"][0]["kind"] == HistoryKind.finding
    assert (await client.call(p.HISTORY_LIST, cursor=page["next_cursor"]))["items"][0]["ref"] == sha
    ctx = ErrorContext.model_validate(await client.call(p.ERROR_CONTEXT, finding_id=fid))
    assert ctx.introduced_by.id == dev


async def test_errors(client, w):
    for method, params in ((p.ATTEMPT_GET, {"attempt_id": 99}), (p.ATTEMPT_EVENTS, {"attempt_id": 99}),
                           (p.COMMIT_LIST, {"task_id": 99}), (p.COMMIT_GET, {"sha": "0" * 40}),
                           (p.ERROR_CONTEXT, {"finding_id": 99})):
        await rejects(client, p.NOT_FOUND, method, **params)
    await rejects(client, p.VALIDATION_ERROR, p.HISTORY_LIST, cursor="garbage")
    w.dev(), w.dev()
    w.db._conn.execute("UPDATE commits SET sha='abcdef0' || substr(sha, 8)")
    await rejects(client, p.VALIDATION_ERROR, p.COMMIT_GET, sha="abcdef0")


@pytest.mark.parametrize("sha", ["abc", "ABCDEF0", "abcdef0\n", "abcdef%", ""])
async def test_direct_calls_validate_the_sha_too(svc, sha):
    with pytest.raises(p.ApiError) as e:
        await svc.get_commit(sha)
    assert e.value.code == p.VALIDATION_ERROR


async def test_worst_case_payloads_fit_the_wire(client, w):
    """Escape characters grow six times in JSON."""
    db = w.db
    a = db.start_attempt(w.task.id, Step.DEV, w.agents["dev"])
    db.record_prompt(a.id, "\x1b" * (h.PROMPT_MAX_BYTES + 5), [])
    for _ in range(80):
        db.append_event(a.id, AttemptEventIn(kind=EventKind.tool_result, file=FILE, payload="\x1b" * h.EVENT_MAX_BYTES))
    db.interrupt_attempt(a.id)
    dev = w.dev()
    db._conn.execute("UPDATE commits SET diff=?, attempt_id=?", ("\x1b" * h.DIFF_MAX_BYTES, a.id))
    (fid,) = w.find(finding(kind=AttributionKind.blame, by=a.id))
    db._conn.execute("UPDATE attempts SET prompt=(SELECT prompt FROM attempts WHERE id=?) WHERE step='REVIEW'", (a.id,))
    ctx = ErrorContext.model_validate(await client.call(p.ERROR_CONTEXT, finding_id=fid))
    assert ctx.commit.diff == "\x1b" * h.DIFF_MAX_BYTES and ctx.events_recorded and dev
    seen, seq = 0, 0
    while (page := await client.call(p.ATTEMPT_EVENTS, attempt_id=a.id, from_seq=seq, limit=500, file=FILE))["events"]:
        seen, seq = seen + len(page["events"]), page["next_seq"]
    assert seen == len(db.read_events(a.id, 0, 500, file=FILE, max_bytes=10**9)) > 70


async def test_thousands_of_input_findings_fit_the_wire(client, w):
    """What the checks report when an agent touches thousands of protected files with long names."""
    db = w.db
    long = "/".join(["\x01" * 250] * 16)
    w.find(*(finding(f"f{i}", file=f"{long}/{i}") for i in range(1900)), step=Step.CHECKS)
    a = db.start_attempt(w.task.id, Step.DEV, w.agents["dev"])
    db.record_prompt(a.id, "\x01" * h.PROMPT_MAX_BYTES, [f.id for f in db.list_findings(w.task.id)])
    w.finish(a)
    (fid,) = w.find(finding(kind=AttributionKind.blame, by=a.id))
    got = await client.call(p.ATTEMPT_GET, attempt_id=a.id)
    assert got["input_findings"] and len(got["input_findings"]) + got["input_findings_omitted"] == 1900
    ctx = await client.call(p.ERROR_CONTEXT, finding_id=fid)
    assert ctx["introduced_by"]["input_findings_omitted"] == got["input_findings_omitted"]


async def test_thousands_of_findings_do_not_break_the_task_card(client, w):
    path = "/".join(["\x01" * 250] * 16)
    w.find(*(finding(f"f{i}", file=f"{path}/{i}") for i in range(2500)), step=Step.CHECKS)
    errors = await client.call(p.TASK_ERRORS, task_id=w.task.id)
    assert errors["errors"] and len(errors["errors"]) + errors["omitted"] == 2500
    detail = await client.call(p.TASK_GET, task_id=w.task.id)
    assert detail["open_findings"] and len(detail["open_findings"]) + detail["open_findings_omitted"] == 2500


async def test_nothing_is_omitted_normally(client, w):
    w.find(finding("a"))
    assert (await client.call(p.TASK_ERRORS, task_id=w.task.id))["omitted"] == 0
    assert (await client.call(p.TASK_GET, task_id=w.task.id))["open_findings_omitted"] == 0


async def test_few_but_enormous_findings_fit_the_wire_too(client, w):
    w.find(*(finding("f").model_copy(update={"scenario": "\x01" * h.TEXT_MAX_BYTES}) for _ in range(300)))
    errors = await client.call(p.TASK_ERRORS, task_id=w.task.id)
    assert 0 < len(errors["errors"]) == 300 - errors["omitted"]
    assert (await client.call(p.TASK_GET, task_id=w.task.id))["open_findings_omitted"] == errors["omitted"]
