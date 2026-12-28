"""What HistoryStore writes: prompts, agent actions, commits; limits, redaction and purge."""
import math
import sqlite3
import stat
from datetime import UTC, datetime, timedelta

import pytest

from agent_orchestrator.db import Database
from agent_orchestrator.db import history as h
from agent_orchestrator.history.events import SERVICE
from agent_orchestrator.models import (
    AttemptEventIn, AttemptStatus, Attribution, AttributionKind, CommitDetail, CommitFile, EventKind, FindingIn,
    LogStream, Outcome, Project, Severity, Step, StepResult, Task, TaskState, Transition,
)

from .conftest import make_agent

SHA, PARENT = "a" * 40, "b" * 40
TOKEN = "tok-SECRETSECRET"


def ev(payload="x", kind=EventKind.text, **kw):
    return AttemptEventIn(kind=kind, payload=payload, **kw)


def commit(sha=SHA, diff="diff --git a/a b/a\n+x\n", **kw):
    kw = {"task_id": 0, "attempt_id": 0, "parent": PARENT, "subject": "s", "agent_name": "dev-1", **kw}
    return CommitDetail(sha=sha, diff=diff, **kw)


def new_task(db, project):
    return db.add_task(Task(project_id=project.id, title="t", description="d", acceptance_criteria=["a"]))


def finish(db, attempt, outcome=Outcome.ok, state=TaskState.CHECKS, **result):
    return db.finish_step(attempt.id, StepResult(outcome=outcome, **result),
                          Transition(new_state=state, returns=0, crashes=0), {})


@pytest.fixture
def dev(db, task, agent):
    return db.start_attempt(task.id, Step.DEV, agent)


# ---- prompt ----

def test_prompt_is_stored_exactly_and_only_read_on_demand(db, task, dev):
    assert db.attempt_detail(dev.id).prompt is None and db.attempt_detail(dev.id).input_findings == []
    prompt = "# Задача\r\n\t\x1b[31m\x00конец "
    db.record_prompt(dev.id, prompt, [])
    detail = db.attempt_detail(dev.id)
    assert detail.prompt == prompt and detail.agent_snapshot.name == "dev-1"
    assert db.attempt_detail(999) is None
    seen = []
    db._conn.set_trace_callback(seen.append)
    db.get_attempt(dev.id), db.list_attempts(task.id), db.running_attempts()
    db._conn.set_trace_callback(None)
    assert len(seen) == 3 and not any("prompt" in s or "*" in s for s in seen)


def test_input_findings_come_back_in_order(db, task, dev):
    rev = db.start_attempt(task.id, Step.REVIEW, None)
    finish(db, rev, Outcome.fail, findings=[FindingIn(severity=Severity.high, title=t, scenario="s") for t in "abc"])
    a, b, c = (f.id for f in db.list_findings(task.id))
    db.record_prompt(dev.id, "p", [c, a])
    assert [e.title for e in db.attempt_detail(dev.id).input_findings] == ["c", "a"]


def test_huge_prompt_is_cut_with_a_visible_mark(db, dev):
    db.record_prompt(dev.id, "я" * (h.PROMPT_MAX_BYTES // 2 + 10), [])
    got = db.attempt_detail(dev.id).prompt
    assert "промпт обрезан" in got[-200:] and len(got.encode()) < h.PROMPT_MAX_BYTES + 300


# ---- events ----

def test_events_round_trip(db, dev):
    one = db.append_event(dev.id, ev("смотрю"))
    two = db.append_event(dev.id, ev("{}", EventKind.tool_use, tool="Edit", file="a.py", tool_use_id="t1"))
    assert (one.seq, two.seq, two.attempt_id, two.truncated) == (1, 2, dev.id, False)
    assert db.read_events(dev.id, 0, 10) == [one, two]
    assert db.read_events(dev.id, 2, 10) == [two] == db.read_events(dev.id, 0, 10, file="a.py")
    assert db.read_events(dev.id, 0, 1) == [one] and db.read_events(dev.id, 3, 10) == []


@pytest.mark.parametrize("char", ["я", "€", "😀"])
@pytest.mark.parametrize("shift", range(4))
def test_long_event_is_cut_between_characters(db, dev, char, shift):
    text = "a" * shift + char * (h.EVENT_MAX_BYTES // len(char.encode()) + 5)
    got = db.append_event(dev.id, ev(text))
    size = len(got.payload.encode())
    assert got.truncated and text.startswith(got.payload) and h.EVENT_MAX_BYTES - 4 < size <= h.EVENT_MAX_BYTES
    assert db.read_events(dev.id, 0, 1) == [got]


def test_event_at_the_limit_is_not_marked(db, dev):
    assert not db.append_event(dev.id, ev("a" * h.EVENT_MAX_BYTES)).truncated


def test_attempt_cap_ends_with_one_mark_and_survives_reopen(tmp_path):
    def reopen():
        return Database(tmp_path / "cap.db", event_cap_bytes=10_000, redact=str)

    db = reopen()
    db.migrate()
    t = new_task(db, db.save_project(Project(name="demo", repo="r", remote_url="u")))
    a, b = (db.start_attempt(t.id, Step.DEV, None) for _ in range(2))
    db.append_event(a.id, ev(h.EVENTS_TRUNCATED_TEXT))  # an agent saying these words must not stop the recording
    db.close()
    db = reopen()
    assert db.append_event(a.id, ev("я" * 2000)) is not None
    db.close()
    db = reopen()
    assert db.append_event(a.id, ev("я" * 4000)) is None
    db.close()
    db = reopen()
    assert db.append_event(a.id, ev("y")) is None
    got = db.read_events(a.id, 0, 10)
    assert [e.truncated for e in got] == [False, False, True] and got[-1].payload == h.EVENTS_TRUNCATED_TEXT
    assert [e.tool for e in got] == [None, None, SERVICE]
    assert db.append_event(b.id, ev("y")).seq == 1
    db.close()


def test_a_flood_of_empty_events_is_capped_too(db, dev):
    db._event_cap_bytes = 5000
    for _ in range(500):
        db.append_event(dev.id, ev(""))
    assert len(db.read_events(dev.id, 0, 500)) < 100


@pytest.mark.parametrize("column", ["payload", "file", "tool", "tool_use_id"])
def test_every_stored_column_counts_towards_the_cap(tmp_path, column):
    def reopen():
        return Database(tmp_path / "c.db", event_cap_bytes=20_000, redact=str)

    db = reopen()
    db.migrate()
    t = new_task(db, db.save_project(Project(name="demo", repo="r", remote_url="u")))
    a = db.start_attempt(t.id, Step.DEV, None)
    event = ev(**{"payload": "", column: "😀" * 200})  # 800 bytes
    n = 0
    while db.append_event(a.id, event) is not None:
        n += 1
        if n == 10:  # the size read back from the file must agree with the running one
            db.close()
            db = reopen()
    assert n == 20_000 // (800 + h.EVENT_OVERHEAD)
    db.close()


def test_a_tool_named_like_the_service_does_not_stop_the_recording(db, dev):
    forged = ev("y" * (h.EVENT_MAX_BYTES + 1), EventKind.tool_use, tool=SERVICE)
    assert db.append_event(dev.id, forged).truncated
    db._event_state.clear()
    assert db.append_event(dev.id, ev("next")) is not None


def test_events_per_attempt_are_bounded(db, dev, monkeypatch):
    monkeypatch.setattr(h, "EVENTS_MAX", 5)
    got = [db.append_event(dev.id, ev(str(i))) for i in range(8)]
    assert [e is not None for e in got] == [True] * 5 + [False] * 3
    db._event_state.clear()
    assert db.append_event(dev.id, ev("again")) is None
    assert [e.tool for e in db.read_events(dev.id, 0, 50)] == [None] * 5 + [SERVICE]


def test_nothing_is_scrubbed_once_recording_stopped(db, dev):
    db._event_cap_bytes = 10
    db.append_event(dev.id, ev("x"))
    seen = []
    db._redact = lambda s: seen.append(s) or s
    assert db.append_event(dev.id, ev("y" * 1000)) is None and seen == []


def test_a_batch_is_one_transaction(db, dev):
    seen = []
    db._conn.set_trace_callback(seen.append)
    got = db.append_events(dev.id, [ev(str(i)) for i in range(50)])
    db._conn.set_trace_callback(None)
    assert seen.count("BEGIN IMMEDIATE") == 1 and [e.seq for e in got] == list(range(1, 51))
    assert db.read_events(dev.id, 0, 100) == got and db.append_events(dev.id, []) == []


def test_a_batch_stops_at_the_cap_with_one_mark(db, dev):
    db._event_cap_bytes = 350
    got = db.append_events(dev.id, [ev("x") for _ in range(9)])
    assert len(got) == 3 and [e.tool for e in db.read_events(dev.id, 0, 20)] == [None] * 3 + [SERVICE]


def test_page_is_bounded_by_encoded_size_but_always_advances(db, dev):
    for _ in range(4):
        db.append_event(dev.id, ev("\x1b" * 1000))  # 6000 bytes each in JSON
    assert len(db.read_events(dev.id, 0, 10, max_bytes=13_000)) == 2
    seen, seq = [], 0
    while page := db.read_events(dev.id, seq, 10, max_bytes=1):
        assert len(page) == 1
        seen += page
        seq = page[-1].seq + 1
    assert [e.seq for e in seen] == [1, 2, 3, 4]


# ---- commits ----

def test_commit_is_stored_with_the_attempt(db, task, dev):
    files = [CommitFile(path="a.py", added=1, deleted=0), CommitFile(path="i.png")]
    finish(db, dev, commit=commit(files=files))
    (row,) = db.list_commits(task.id)
    assert (row.sha, row.parent, row.task_id, row.attempt_id, row.files) == (SHA, PARENT, task.id, dev.id, files)
    assert not hasattr(row, "diff")
    (full,) = db.find_commits(SHA[:7])
    assert full.diff == "diff --git a/a b/a\n+x\n" and not full.diff_truncated
    assert db.list_commits(task.id + 1) == [] and db.find_commits("c" * 7) == []


def test_commit_and_attempt_are_one_transaction(db, task, dev, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("injected")

    monkeypatch.setattr(Database, "_apply_task_fields", staticmethod(boom))
    with pytest.raises(RuntimeError, match="injected"):
        finish(db, dev, commit=commit())
    assert db.list_commits(task.id) == [] and db.get_attempt(dev.id).status == AttemptStatus.running


def test_diff_is_cut_at_two_megabytes_between_characters(db, dev):
    diff = "+" + "я" * (h.DIFF_MAX_BYTES // 2 + 100)
    finish(db, dev, commit=commit(diff=diff))
    (got,) = db.find_commits(SHA)
    assert got.diff_truncated and diff.startswith(got.diff)
    assert h.DIFF_MAX_BYTES - 2 < len(got.diff.encode()) <= h.DIFF_MAX_BYTES


def test_a_diff_already_cut_by_the_caller_stays_marked(db, dev):
    finish(db, dev, commit=commit(diff_truncated=True))
    assert db.find_commits(SHA)[0].diff_truncated


def test_enormous_file_list_is_bounded_and_says_so(db, task, dev):
    files = [CommitFile(path=f"node_modules/{'d' * 80}/{i}.js", added=1, deleted=0) for i in range(30_000)]
    finish(db, dev, commit=commit(files=files))
    got = db.list_commits(task.id)[0].files
    row = db.list_commits(task.id)[0]
    assert got == files[:len(got)] and 100 < len(got) < len(files) and row.files_omitted == len(files) - len(got)
    assert db.find_commits(SHA)[0].files_omitted == row.files_omitted


def test_omitted_files_reported_by_the_caller_are_added(db, task, dev):
    finish(db, dev, commit=commit(files=[CommitFile(path="a")], files_omitted=7))
    assert db.list_commits(task.id)[0].files_omitted == 7


def test_commit_belongs_to_the_agent_of_the_attempt(db, task, dev):
    finish(db, dev, commit=commit(agent_name="reviewer-bob"))
    assert db.list_commits(task.id)[0].agent_name == "dev-1"


def test_prefix_lookup_reports_ambiguity(db, task, agent):
    one, two = "abcdef0" + "1" * 33, "abcdef0" + "2" * 33
    for sha in (one, two):
        finish(db, db.start_attempt(task.id, Step.DEV, agent), commit=commit(sha))
    assert len(db.find_commits("abcdef0")) == 2
    assert [c.sha for c in db.find_commits("abcdef01")] == [one]
    assert [c.sha for c in db.list_commits(task.id)] == [one, two]


# ---- redaction ----

def test_redaction_covers_every_agent_text_and_runs_before_cutting(tmp_path):
    db = Database(tmp_path / "r.db", redact=lambda s: s.replace(TOKEN, "***"))
    db.migrate()
    p = db.save_project(Project(name="demo", repo="r", remote_url="u"))
    a = db.start_attempt(new_task(db, p).id, Step.DEV, db.save_agent(make_agent(p.id)))
    db.record_prompt(a.id, "p " + TOKEN, [])
    straddling = "a" * (h.EVENT_MAX_BYTES - 8) + TOKEN  # cutting first would leave half of the token
    got = db.append_event(a.id, ev(straddling, EventKind.tool_use, tool=TOKEN, file=TOKEN, tool_use_id=TOKEN))
    assert "tok-" not in got.payload
    assert db.append_log(a.id, LogStream.stdout, "log " + TOKEN).text == "log ***"
    f = FindingIn(severity=Severity.critical, title=TOKEN, scenario=TOKEN, detail=TOKEN, file=TOKEN, category=TOKEN,
                  attribution=Attribution(kind=AttributionKind.unknown, snippet=TOKEN, commit_subject=TOKEN))
    result = StepResult(
        outcome=Outcome.crash, summary=TOKEN, error=TOKEN, findings=[f],
        commit=commit(diff="a" * (h.DIFF_MAX_BYTES - 8) + TOKEN, subject=TOKEN, files=[CommitFile(path=TOKEN)]))
    db.finish_step(a.id, result, Transition(
        new_state=TaskState.BLOCKED, returns=0, crashes=3, blocked_reason=TOKEN, blocked_step=Step.DEV,
        events=["blocked", "critical_finding"]), {})
    assert db.find_commits(SHA)[0].diff.endswith("***") and db.get_attempt(a.id).error == "***"
    dump = "\n".join(db._conn.iterdump())
    assert "tok-" not in dump and "***" in dump
    db.close()


def test_lone_surrogates_do_not_break_a_write(db, dev):
    db._redact = lambda s: s + "\ud800"  # the store itself must survive them, whoever lets one through
    assert db.append_event(dev.id, ev("x")).payload == "x?"
    db.record_prompt(dev.id, "p", [])
    assert db.append_log(dev.id, LogStream.stdout, "y").text == "y?"
    finish(db, dev, commit=commit(), summary="s")
    assert db.get_attempt(dev.id).summary == "s?"


# ---- texts kept forever are bounded ----

def test_unbounded_agent_texts_are_cut_with_a_mark(db, task, dev):
    big = "я" * 1_000_000
    finish(db, dev, Outcome.crash, error=big, summary=big,
           findings=[FindingIn(severity=Severity.high, title=big, scenario=big)])
    a, (f,) = db.get_attempt(dev.id), db.list_findings(task.id)
    for text in (a.error, a.summary, f.title, f.scenario):
        assert len(text.encode()) < 70_000 and text.endswith("[обрезано]")


@pytest.mark.parametrize("line,want", [
    (1, 1), (2**31 - 1, 2**31 - 1), (0, None), (-1, None), (2**31, None), (10**30, None), (None, None)])
def test_impossible_lines_do_not_lose_the_findings(db, task, dev, line, want):
    f = FindingIn(severity=Severity.critical, title="t", scenario="s", file="a.py", line=line)
    db.finish_step(dev.id, StepResult(outcome=Outcome.fail, findings=[f]),
                   Transition(new_state=TaskState.DEV, returns=1, crashes=0, events=["critical_finding"]), {})
    got = db.list_findings(task.id)[0]
    assert (got.file, got.line) == ("a.py", want)
    assert db.pending_outbox(5)[0].text.endswith(f"a.py:{want}" if want else "a.py")


@pytest.mark.parametrize("cost", [math.nan, math.inf, -math.inf, -5.0, 1e300])
def test_impossible_cost_does_not_lose_the_step(db, task, dev, cost):
    finish(db, dev, Outcome.fail, cost_usd=cost, findings=[FindingIn(severity=Severity.low, title="t", scenario="s")])
    assert db.get_attempt(dev.id).cost_usd == db.get_task(task.id).cost_usd == 0 and db.list_findings(task.id)


def test_finding_names_are_cut_too(db, task, dev):
    big = "я" * 100_000
    finish(db, dev, Outcome.fail, findings=[FindingIn(
        severity=Severity.low, title="t", scenario="s", file=big, category=big,
        attribution=Attribution(kind=AttributionKind.blame, commit=SHA, commit_subject=big))])
    (e,) = db.task_errors(task.id)
    assert len(e.file.encode()) < 5000 and len(e.category.encode()) < 300 and len(e.commit_subject.encode()) < 2100


# ---- input findings and the prompt on the wire ----

def test_input_findings_are_bounded_by_count(db, task, dev):
    rev = db.start_attempt(task.id, Step.REVIEW, None)
    finish(db, rev, Outcome.fail, findings=[
        FindingIn(severity=Severity.high, title=str(i), scenario="s") for i in range(h.INPUT_FINDINGS_MAX + 5)])
    ids = [f.id for f in db.list_findings(task.id)]
    db.record_prompt(dev.id, "p", ids)
    got = db.attempt_detail(dev.id)
    assert [f.finding_id for f in got.input_findings] == ids[:h.INPUT_FINDINGS_MAX] and got.input_findings_omitted == 5
    db.record_prompt(dev.id, "p", ids[:3])
    assert db.attempt_detail(dev.id).input_findings_omitted == 0


def test_input_findings_are_bounded_by_size(db, task, dev):
    rev = db.start_attempt(task.id, Step.REVIEW, None)
    finish(db, rev, Outcome.fail, findings=[
        FindingIn(severity=Severity.high, title="t", scenario="\x01" * 60_000) for _ in range(30)])
    db.record_prompt(dev.id, "p", [f.id for f in db.list_findings(task.id)])
    got = db.attempt_detail(dev.id)
    assert 0 < len(got.input_findings) < 30 == len(got.input_findings) + got.input_findings_omitted
    assert h.wire_size(got) < h.INPUT_FINDINGS_MAX_BYTES + 10_000


def test_a_prompt_of_control_characters_is_bounded_on_the_wire(db, dev):
    db.record_prompt(dev.id, "\x01" * h.PROMPT_MAX_BYTES, [])
    got = db.attempt_detail(dev.id)
    assert "промпт обрезан" in got.prompt[-200:] and h.wire_size(got) <= h.PROMPT_MAX_WIRE_BYTES + 2000


def test_database_file_is_private(tmp_path):
    for existing in (False, True):
        path = tmp_path / f"{existing}.db"
        if existing:
            path.touch(0o644)
        db = Database(path, redact=str)
        db.migrate()
        modes = {f.name: stat.S_IMODE(f.stat().st_mode) for f in tmp_path.glob(f"{existing}.db*")}
        assert len(modes) == 3 and set(modes.values()) == {0o600}
        db.close()


# ---- purge ----

def test_purge_removes_details_only_from_finished_tasks(db, project, agent):
    now = datetime(2026, 6, 1, tzinfo=UTC)
    ids = {}
    for state, days in ((TaskState.HUMAN, 40), (TaskState.BLOCKED, 40), (TaskState.DEV, 40), (TaskState.HUMAN, 5)):
        a = db.start_attempt(new_task(db, project).id, Step.DEV, agent)
        db.record_prompt(a.id, "prompt", [])
        db.append_event(a.id, ev())
        sha = f"{a.id:040x}"
        finish(db, a, state=state, commit=commit(sha), findings=[
            FindingIn(severity=Severity.low, title="f", scenario="s")])
        when = (now - timedelta(days=days)).isoformat()
        db._conn.execute("UPDATE attempts SET finished_at=? WHERE id=?", (when, a.id))
        ids[state, days] = a.id, sha
    db.purge_logs(now, 30)
    left = {k: len(db.read_events(aid, 0, 10)) for k, (aid, _) in ids.items()}
    assert left == {(TaskState.HUMAN, 40): 0, (TaskState.BLOCKED, 40): 0, (TaskState.DEV, 40): 1,
                    (TaskState.HUMAN, 5): 1}
    for aid, sha in ids.values():
        assert db.attempt_detail(aid).prompt == "prompt" and db.find_commits(sha)[0].diff
        assert db.list_findings(db.get_attempt(aid).task_id)


def test_purge_handles_more_attempts_than_sql_parameters(db, project):
    t = new_task(db, project).id
    limit = db._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 5)
    try:
        db._conn.executemany(
            "INSERT INTO attempts(task_id, step, number, status, finished_at, started_at)"
            " VALUES (?, 'DEV', ?, 'finished', '2020-01-01T00:00:00+00:00', '')", [(t, n) for n in range(1, 9)])
        db._conn.execute("INSERT INTO logs VALUES (1, 1, '', 'stdout', 'x')")
        db._conn.execute("UPDATE tasks SET state='HUMAN'")
        db.purge_logs(datetime(2026, 6, 1, tzinfo=UTC), 30)
        assert db.read_log(1, 0, 10) == []
    finally:
        db._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)


def test_a_database_without_a_redactor_cannot_be_made(tmp_path):
    with pytest.raises(TypeError, match="redact"):
        Database(tmp_path / "x.db")
