import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from agent_orchestrator.db import Database
from agent_orchestrator.models import (
    Attribution,
    AttributionKind,
    Check,
    FindingIn,
    FindingStatus,
    LogStream,
    Outcome,
    Project,
    Role,
    Severity,
    Step,
    StepResult,
    Task,
    TaskState,
    Transition,
)

from .conftest import make_agent


def mk_task(project, title="t"):
    return Task(project_id=project.id, title=title, description="d", acceptance_criteria=["a"])


# ---- setup / projects ----

def test_pragmas_and_migrate_idempotent(db):
    db.migrate()
    assert db._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_project_roundtrip_update_archive(db):
    p = db.save_project(Project(name="a", repo="r", remote_url="u", protected_paths=["x"], notify_channel="c"))
    assert p.id and db.get_project(p.id) == p
    p2 = db.save_project(p.model_copy(update={"repo": "r2"}))
    assert p2.id == p.id and db.get_project(p.id).repo == "r2"
    b = db.save_project(Project(name="b", repo="r", remote_url="u"))
    db.archive_project(b.id)
    assert db.get_project(b.id).archived is True
    assert [x.name for x in db.list_projects()] == ["a"]
    assert [x.name for x in db.list_projects(include_archived=True)] == ["a", "b"]
    assert db.get_project(999) is None


def test_checks_replace_and_order(db, project):
    db.save_checks(project.id, [Check(project_id=project.id, position=2, name="b", command="y"),
                                Check(project_id=project.id, position=1, name="a", command="x")])
    assert [c.name for c in db.list_checks(project.id)] == ["a", "b"]
    db.save_checks(project.id, [Check(project_id=project.id, position=1, name="z", command="z")])
    assert [c.name for c in db.list_checks(project.id)] == ["z"]


# ---- agents ----

def test_active_agent_switch_same_transaction(db, project):
    a1 = db.save_agent(make_agent(project.id, "d1"))
    a2 = db.save_agent(make_agent(project.id, "d2"))
    assert db.active_agent(project.id, Role.dev).id == a2.id
    assert [a.active for a in db.list_agents(project.id)] == [False, True]
    other = db.save_agent(make_agent(project.id, "rev", Role.reviewer))
    assert db.active_agent(project.id, Role.reviewer).id == other.id
    assert db.active_agent(project.id, Role.qa) is None
    # reactivating an older agent via update
    db.save_agent(a1.model_copy(update={"active": True}))
    assert db.active_agent(project.id, Role.dev).id == a1.id
    assert sum(a.active for a in db.list_agents(project.id) if a.role == Role.dev) == 1


# ---- tasks ----

def test_task_listing_order_and_runnable(db, project):
    t1 = db.add_task(mk_task(project, "1"))
    t2 = db.add_task(mk_task(project, "2"))
    t3 = db.add_task(mk_task(project, "3"))
    assert db.next_runnable_task().id == t1.id
    db.update_task(t3.id, state=TaskState.BLOCKED)
    db.update_task(t2.id, state=TaskState.HUMAN)
    assert [t.id for t in db.list_tasks()] == [t2.id, t3.id, t1.id]
    assert [t.id for t in db.list_tasks(state=TaskState.BLOCKED)] == [t3.id]
    assert [t.id for t in db.list_tasks(project_id=project.id + 5)] == []
    db.update_task(t1.id, paused=True)
    assert db.next_runnable_task() is None
    db.update_task(t1.id, paused=False)
    assert db.next_runnable_task().id == t1.id
    db.archive_project(project.id)
    assert db.next_runnable_task() is None


def test_update_task_fields_and_timestamps(db, task):
    assert task.created_at.utcoffset() == timedelta(0)
    t = db.update_task(task.id, branch="b", cost_usd=1.5, blocked_step=Step.DEV, state=TaskState.DEV)
    assert (t.branch, t.cost_usd, t.blocked_step, t.state) == ("b", 1.5, Step.DEV, TaskState.DEV)
    assert t.updated_at >= task.updated_at
    raw = db._conn.execute("select created_at from tasks").fetchone()[0]
    assert raw.endswith("+00:00")
    with pytest.raises(ValueError):
        db.update_task(task.id, bogus=1)


# ---- attempts ----

def test_attempt_numbering_snapshot_interrupt(db, task, agent):
    a1 = db.start_attempt(task.id, Step.DEV, agent)
    a2 = db.start_attempt(task.id, Step.DEV, agent)
    c1 = db.start_attempt(task.id, Step.CHECKS, None)
    assert (a1.number, a2.number, c1.number) == (1, 2, 1)
    assert a1.agent_snapshot.name == agent.name and a1.agent_id == agent.id
    assert c1.agent_snapshot is None and c1.agent_id is None
    assert {a.id for a in db.running_attempts()} == {a1.id, a2.id, c1.id}
    db.interrupt_attempt(a1.id)
    got = db.get_attempt(a1.id)
    assert got.status.value == "interrupted" and got.finished_at is not None
    assert a1.id not in {a.id for a in db.running_attempts()}
    assert [a.id for a in db.list_attempts(task.id)] == [a1.id, a2.id, c1.id]
    db.set_attempt_commits(a2.id, "base", "head")
    got = db.get_attempt(a2.id)
    assert (got.base_sha, got.commit_sha) == ("base", "head")


# ---- finish_step ----

def finish(db, task, attempt, outcome=Outcome.ok, findings=(), transition=None, updates=None, cost=0.25):
    tr = transition or Transition(new_state=TaskState.CHECKS, returns=0, crashes=0)
    return db.finish_step(
        attempt.id, StepResult(outcome=outcome, summary="done", findings=list(findings), cost_usd=cost),
        tr, updates or {},
    )


def test_finish_step_applies_everything(db, task, agent):
    a = db.start_attempt(task.id, Step.DEV, agent)
    t = finish(db, task, a, updates={"head_commit": "abc"})
    assert t.state == TaskState.CHECKS and t.head_commit == "abc" and t.cost_usd == 0.25
    got = db.get_attempt(a.id)
    assert got.status.value == "finished" and got.outcome == Outcome.ok
    assert got.summary == "done" and got.cost_usd == 0.25 and got.finished_at is not None
    a2 = db.start_attempt(task.id, Step.CHECKS, None)
    assert finish(db, task, a2, cost=0.5).cost_usd == 0.75


def test_finish_step_findings_attribution_and_outbox_texts(db, task, agent):
    dev = db.start_attempt(task.id, Step.DEV, agent)
    db.set_attempt_commits(dev.id, "0" * 7, "deadbeefcafe")
    rev = db.start_attempt(task.id, Step.REVIEW, None)
    attr = Attribution(kind=AttributionKind.blame, commit="deadbeefcafe", commit_subject="feat: x",
                       attempt_id=dev.id, snippet="boom()")
    fs = [
        FindingIn(severity=Severity.critical, title="Падает", scenario="s", file="a.py", line=7,
                  detail="Traceback", attribution=attr),
        FindingIn(severity=Severity.low, title="Мелочь", scenario="s2"),
    ]
    tr = Transition(new_state=TaskState.DEV, returns=1, crashes=0, events=["critical_finding"])
    finish(db, task, rev, Outcome.fail, fs, tr)
    got = db.list_findings(task.id)
    assert len(got) == 2 and all(f.status == FindingStatus.open for f in got)
    f0, f1 = got
    assert f0.attribution == attr and f0.detail == "Traceback" and f0.attempt_id == rev.id
    assert f1.attribution.kind == AttributionKind.unknown
    row = db._conn.execute("select introduced_commit, introduced_attempt_id, attribution, snippet, commit_subject "
                           "from findings where id=?", (f0.id,)).fetchone()
    assert tuple(row) == ("deadbeefcafe", dev.id, "blame", "boom()", "feat: x")
    out = db.pending_outbox(10)
    assert [m.event for m in out] == ["critical_finding"]
    assert out[0].text == f"Критичное замечание в задаче #{task.id}: Падает — a.py:7, коммит deadbee агента dev-1"
    assert out[0].task_id == task.id
    t = db.get_task(task.id)
    assert (t.state, t.returns) == (TaskState.DEV, 1)
    db.set_findings_status([f0.id], FindingStatus.fixed)
    assert [f.id for f in db.list_findings(task.id, FindingStatus.fixed)] == [f0.id]
    assert [f.id for f in db.list_findings(task.id, FindingStatus.open)] == [f1.id]


def test_critical_text_fallbacks(db, task):
    a = db.start_attempt(task.id, Step.REVIEW, None)
    fs = [
        FindingIn(severity=Severity.critical, title="Старое", scenario="s", file="o.py", line=3,
                  attribution=Attribution(kind=AttributionKind.preexisting)),
        FindingIn(severity=Severity.critical, title="Без места", scenario="s"),
    ]
    finish(db, task, a, Outcome.fail, fs,
           Transition(new_state=TaskState.DEV, returns=1, crashes=0, events=["critical_finding"]))
    texts = [m.text for m in db.pending_outbox(10)]
    assert texts == [f"Критичное замечание в задаче #{task.id}: Старое — o.py:3",
                     f"Критичное замечание в задаче #{task.id}: Без места"]


def test_pr_ready_and_blocked_texts(db, task):
    a = db.start_attempt(task.id, Step.PUBLISH, None)
    tr = Transition(new_state=TaskState.HUMAN, returns=0, crashes=0, events=["pr_ready"])
    t = finish(db, task, a, transition=tr, updates={"pr_url": "http://pr/1"})
    assert t.pr_url == "http://pr/1"
    a2 = db.start_attempt(task.id, Step.DEV, None)
    tr2 = Transition(new_state=TaskState.BLOCKED, returns=0, crashes=3, blocked_reason="сбой",
                     blocked_step=Step.DEV, events=["blocked"])
    t2 = finish(db, task, a2, Outcome.crash, transition=tr2)
    assert (t2.state, t2.blocked_reason, t2.blocked_step, t2.crashes) == (TaskState.BLOCKED, "сбой", Step.DEV, 3)
    assert [m.text for m in db.pending_outbox(10)] == [
        "PR готов: Сделать X http://pr/1",
        f"Задача #{task.id} в BLOCKED: сбой",
    ]


def test_finish_step_is_atomic(db, task, monkeypatch):
    a = db.start_attempt(task.id, Step.REVIEW, None)

    def boom(*args, **kw):
        raise RuntimeError("injected")

    monkeypatch.setattr(Database, "_insert_outbox", boom)
    fs = [FindingIn(severity=Severity.critical, title="x", scenario="s")]
    tr = Transition(new_state=TaskState.BLOCKED, returns=9, crashes=0, blocked_reason="r",
                    blocked_step=Step.DEV, events=["blocked"])
    with pytest.raises(RuntimeError, match="injected"):
        finish(db, task, a, Outcome.fail, fs, tr, {"head_commit": "zzz"})
    assert db.get_attempt(a.id).status.value == "running"
    assert db.list_findings(task.id) == []
    t = db.get_task(task.id)
    assert (t.state, t.returns, t.head_commit, t.cost_usd, t.blocked_reason) == (task.state, 0, None, 0.0, None)
    assert db.pending_outbox(10) == []
    # connection is usable afterwards
    monkeypatch.undo()
    finish(db, task, a)
    assert db.get_attempt(a.id).status.value == "finished"


# ---- error attribution queries ----

def seed_errors(db, project, task, agent):
    dev = db.start_attempt(task.id, Step.DEV, agent)
    db.set_attempt_commits(dev.id, "b0", "c0ffee1234")
    chk = db.start_attempt(task.id, Step.CHECKS, None)
    rev = db.start_attempt(task.id, Step.REVIEW, None)
    attr = Attribution(kind=AttributionKind.blame, commit="c0ffee1234", commit_subject="dev: part",
                       attempt_id=dev.id, snippet="x = 1/0")
    tr = Transition(new_state=TaskState.DEV, returns=1, crashes=0)
    finish(db, task, chk, Outcome.fail, [FindingIn(severity=Severity.high, title="check", scenario="s", detail="E")],
           tr)
    finish(db, task, rev, Outcome.fail, [
        FindingIn(severity=Severity.high, title="div", scenario="sc", file="m.py", line=4, detail="ZeroDivisionError",
                  attribution=attr)], tr)
    return dev, chk, rev


def test_task_errors_and_errors_by_agent(db, project, task, agent):
    dev, chk, rev = seed_errors(db, project, task, agent)
    errs = db.task_errors(task.id)
    assert [e.title for e in errs] == ["div", "check"]  # newest first
    e = errs[0]
    assert (e.attribution, e.introduced_commit, e.commit_subject) == (AttributionKind.blame, "c0ffee1234", "dev: part")
    assert (e.introduced_attempt_id, e.introduced_step, e.introduced_attempt_number) == (dev.id, Step.DEV, 1)
    assert (e.introduced_agent_name, e.introduced_agent_role, e.introduced_agent_model) == ("dev-1", Role.dev, "m")
    assert (e.attempt_id, e.attempt_step, e.attempt_number, e.attempt_agent_name) == (rev.id, Step.REVIEW, 1, None)
    assert (e.file, e.line, e.snippet, e.detail) == ("m.py", 4, "x = 1/0", "ZeroDivisionError")
    assert (e.task_id, e.task_title, e.status) == (task.id, "Сделать X", FindingStatus.open)
    e1 = errs[1]
    assert e1.attribution == AttributionKind.unknown and e1.introduced_agent_name is None
    by = db.errors_by_agent(project.id, "dev-1")
    assert [x.title for x in by] == ["div"]
    assert db.errors_by_agent(project.id, "nobody") == []
    assert db.errors_by_agent(project.id + 1, "dev-1") == []
    assert db.task_errors(task.id + 1) == []


# ---- logs ----

def test_logs_seq_read_and_cap(db, task):
    a = db.start_attempt(task.id, Step.DEV, None)
    l1 = db.append_log(a.id, LogStream.stdout, "one")
    l2 = db.append_log(a.id, LogStream.stderr, "two")
    assert (l1.seq, l2.seq) == (1, 2)
    assert [x.text for x in db.read_log(a.id, 2, 10)] == ["two"]
    assert [x.text for x in db.read_log(a.id, 0, 1)] == ["one"]
    assert db.read_log(a.id, 3, 10) == []
    big = "я" * 1_000_000  # 2 bytes per char
    got = [db.append_log(a.id, LogStream.stdout, big) for _ in range(3)]
    assert [g is not None for g in got] == [True, True, False]  # 2 MB each; the third passes the 5 MB cap
    assert db.append_log(a.id, LogStream.stdout, "more") is None
    lines = db.read_log(a.id, 0, 100)
    system = [x for x in lines if x.stream == LogStream.system]
    assert [x.text for x in system] == ["лог обрезан: превышен лимит 5 МБ"]
    assert lines[-1] is system[0] and len(lines) == 5
    # cap state is per attempt
    b = db.start_attempt(task.id, Step.CHECKS, None)
    assert db.append_log(b.id, LogStream.stdout, "x").seq == 1


def test_log_cap_survives_reopen(tmp_path, task, db):
    a = db.start_attempt(task.id, Step.DEV, None)
    db.append_log(a.id, LogStream.stdout, "я" * 2_000_000)
    db.append_log(a.id, LogStream.stdout, "я" * 2_000_000)
    db.close()
    d2 = Database(tmp_path / "state.db", redact=str)
    d2.migrate()
    assert d2.append_log(a.id, LogStream.stdout, "я" * 2_000_000) is None
    assert d2.append_log(a.id, LogStream.stdout, "y") is None
    assert len([x for x in d2.read_log(a.id, 0, 100) if x.stream == LogStream.system]) == 1
    d2.close()


def test_purge_logs(db, project):
    now = datetime(2026, 6, 1, tzinfo=UTC)
    old = now - timedelta(days=40)
    ids = {}
    for state in (TaskState.HUMAN, TaskState.BLOCKED, TaskState.DEV):
        t = db.add_task(mk_task(project, state.value))
        db.update_task(t.id, state=state)
        a = db.start_attempt(t.id, Step.DEV, None)
        db.append_log(a.id, LogStream.stdout, "x")
        db._conn.execute("update attempts set status='finished', finished_at=? where id=?", (old.isoformat(), a.id))
        ids[state] = a.id
    t = db.add_task(mk_task(project, "recent"))
    db.update_task(t.id, state=TaskState.HUMAN)
    recent = db.start_attempt(t.id, Step.DEV, None)
    db.append_log(recent.id, LogStream.stdout, "x")
    db._conn.execute("update attempts set status='finished', finished_at=? where id=?",
                     ((now - timedelta(days=5)).isoformat(), recent.id))
    db.purge_logs(now, 30)
    assert db.read_log(ids[TaskState.HUMAN], 0, 10) == []
    assert db.read_log(ids[TaskState.BLOCKED], 0, 10) == []
    assert len(db.read_log(ids[TaskState.DEV], 0, 10)) == 1
    assert len(db.read_log(recent.id, 0, 10)) == 1


# ---- outbox ----

def test_outbox(db, task):
    db.enqueue(task.id, "e1", "one")
    db.enqueue(None, "e2", "two")
    db.enqueue(task.id, "e3", "three")
    p = db.pending_outbox(2)
    assert [m.text for m in p] == ["one", "two"]
    db.mark_sent(p[0].id)
    assert [m.text for m in db.pending_outbox(10)] == ["two", "three"]
    assert db._conn.execute("select sent_at from outbox where id=?", (p[0].id,)).fetchone()[0].endswith("+00:00")


def test_finish_step_only_for_running_attempt(db, task):
    a = db.start_attempt(task.id, Step.DEV, None)
    db.interrupt_attempt(a.id)
    with pytest.raises(ValueError):
        finish(db, task, a)
    assert db.get_attempt(a.id).status.value == "interrupted"
    assert db.get_task(task.id).cost_usd == 0.0
    b = db.start_attempt(task.id, Step.REVIEW, None)
    tr = Transition(new_state=TaskState.BLOCKED, returns=0, crashes=3, blocked_reason="r",
                    blocked_step=Step.DEV, events=["blocked"])
    fs = [FindingIn(severity=Severity.low, title="x", scenario="s")]
    finish(db, task, b, Outcome.fail, fs, tr)
    with pytest.raises(ValueError):
        finish(db, task, b, Outcome.fail, fs, tr)
    assert db.get_task(task.id).cost_usd == 0.25
    assert len(db.list_findings(task.id)) == 1 and len(db.pending_outbox(10)) == 1


def test_log_cap_concurrent_threads(db, task):
    import threading

    a = db.start_attempt(task.id, Step.DEV, None)
    chunk = "x" * 100_000

    def work():
        for _ in range(40):
            db.append_log(a.id, LogStream.stdout, chunk)

    ts = [threading.Thread(target=work) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    lines = db.read_log(a.id, 0, 1000)
    sys_idx = [i for i, x in enumerate(lines) if x.stream == LogStream.system]
    assert len(sys_idx) == 1 and sys_idx[0] == len(lines) - 1
