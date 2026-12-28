"""Schema 2 -> 3 on a real file built from the frozen schema-2 script."""
import json
import sqlite3
import stat
from pathlib import Path

import pytest

from agent_orchestrator.db import Database
from agent_orchestrator.db.migrations import SCHEMA_VERSION, SchemaError
from agent_orchestrator.models import FindingStatus, Step

SCHEMA_V2 = (Path(__file__).parent / "fixtures" / "schema_v2.sql").read_text("utf-8")
TS = "2026-01-01T00:00:00+00:00"
ROWS = [
    ("projects", dict(id=1, name="demo", repo="o/r", remote_url="/r", protected_paths='["x"]', max_returns=2,
                      enabled_steps='["DEV", "CHECKS", "REVIEW", "PUBLISH"]')),
    ("projects", dict(id=2, name="old", repo="o/old", remote_url="/r", protected_paths="[]", archived=1,
                      enabled_steps='["TESTS", "DEV", "CHECKS", "REVIEW", "QA", "PUBLISH"]')),
    ("checks", dict(id=1, project_id=1, position=0, name="t", command="make test")),
    ("agents", dict(id=1, project_id=1, name="dev-1", role="dev", model="m", prompt="p", allowed_tools='["Read"]')),
    ("tasks", dict(id=1, project_id=1, title="T", description="d", acceptance_criteria='["ok"]', state="REVIEW",
                   head_commit="abc", created_at=TS, updated_at=TS)),
    ("attempts", dict(id=1, task_id=1, agent_id=1, step="DEV", number=1, status="finished", outcome="crash",
                      summary="exit code 1", started_at=TS, finished_at=TS, commit_sha="abc")),
    ("logs", dict(attempt_id=1, seq=1, ts=TS, stream="stdout", text="line")),
    ("findings", dict(id=1, task_id=1, attempt_id=1, severity="high", scenario="s", title="f",
                      introduced_attempt_id=1, attribution="blame")),
    ("outbox", dict(id=1, task_id=1, event="blocked", text="x", created_at=TS)),
]
TABLES = sorted({t for t, _ in ROWS})


def dump(conn):
    conn.row_factory = sqlite3.Row
    return {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2")] for t in TABLES}


@pytest.fixture
def v2_path(tmp_path):
    path = tmp_path / "state.db"
    c = sqlite3.connect(path)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(SCHEMA_V2)
    for table, row in ROWS:
        c.execute(f"INSERT INTO {table}({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
    c.commit()
    c.close()
    return path


def migrated(path):
    db = Database(path, redact=str)
    db.migrate()
    return db


def test_v2_file_migrates_without_losing_a_row(v2_path):
    c = sqlite3.connect(v2_path)
    before = dump(c)
    c.close()
    db = migrated(v2_path)
    after = dump(db._conn)
    assert db._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == str(SCHEMA_VERSION)
    for table in TABLES:
        assert len(after[table]) == len(before[table]) > 0
        for old, new in zip(before[table], after[table]):
            assert {k: new[k] for k in old if k != "enabled_steps"} == {
                k: v for k, v in old.items() if k != "enabled_steps"}
    # every row loads through the models, with "not recorded" defaults
    task, attempt = db.get_task(1), db.get_attempt(1)
    assert task.tainted is False and task.head_commit == "abc"
    assert attempt.error is None and attempt.summary == "exit code 1"
    assert db.list_findings(1, FindingStatus.open)[0].category is None
    db.close()


def test_security_step_is_added_in_pipeline_order_to_every_project(v2_path):
    db = migrated(v2_path)
    demo, old = db.list_projects(include_archived=True)
    assert demo.enabled_steps == [Step.DEV, Step.CHECKS, Step.REVIEW, Step.SECURITY, Step.PUBLISH]
    assert old.archived and old.enabled_steps == list(Step)
    assert demo.sandbox_ro_paths == [] and demo.secret_exceptions == []
    db.close()


def test_backup_is_a_complete_private_v2_copy(v2_path):
    writer = sqlite3.connect(v2_path)  # keeps the WAL alive: these rows are not in the main file yet
    writer.execute("INSERT INTO outbox(event, text, created_at) VALUES ('e', 'only in the wal', ?)", (TS,))
    writer.commit()
    expected = dump(writer)
    migrated(v2_path).close()
    writer.close()
    backup = v2_path.with_name("state.db.bak-v2")
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    c = sqlite3.connect(backup)
    assert c.execute("SELECT value FROM meta").fetchone()[0] == "2" and dump(c) == expected
    c.close()
    assert not list(v2_path.parent.glob("*.tmp*"))


def test_migrating_twice_is_a_noop(v2_path):
    db = migrated(v2_path)
    before = dump(db._conn)
    backup = v2_path.with_name("state.db.bak-v2")
    mtime = backup.stat().st_mtime_ns
    db.migrate()
    db.close()
    db = migrated(v2_path)
    assert dump(db._conn) == before and backup.stat().st_mtime_ns == mtime
    db.close()


def test_failed_migration_leaves_schema_2_and_can_be_repeated(v2_path):
    c = sqlite3.connect(v2_path)
    c.execute("UPDATE projects SET enabled_steps='not json' WHERE id=2")
    c.commit()
    db = Database(v2_path, redact=str)
    with pytest.raises(ValueError):
        db.migrate()
    assert "tainted" not in {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
    assert c.execute("SELECT value FROM meta").fetchone()[0] == "2"
    c.execute("UPDATE projects SET enabled_steps='[\"DEV\", \"CHECKS\", \"REVIEW\", \"PUBLISH\"]' WHERE id=2")
    c.commit()
    c.close()
    db.migrate()
    assert Step.SECURITY in db.get_project(2).enabled_steps
    db.close()


@pytest.mark.parametrize("version", ["4", "1", "x"])
def test_unsupported_schema_is_refused_untouched(v2_path, version):
    c = sqlite3.connect(v2_path)
    c.execute("UPDATE meta SET value=?", (version,))
    c.commit()
    before = dump(c)
    db = Database(v2_path, redact=str)
    with pytest.raises(SchemaError):
        db.migrate()
    db.close()
    assert dump(c) == before and c.execute("SELECT value FROM meta").fetchone()[0] == version
    c.close()
    assert not v2_path.with_name("state.db.bak-v2").exists()


def structure(conn):
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return {
        n: (
            [tuple(r) for r in conn.execute(f"PRAGMA table_info({n})")],
            sorted(tuple(r)[2:] for r in conn.execute(f"PRAGMA foreign_key_list({n})")),
            sorted((r[1], r[2], r[4]) for r in conn.execute(f"PRAGMA index_list({n})")),
        )
        for n in names
    }


def test_migrated_and_fresh_databases_have_the_same_structure(v2_path, tmp_path):
    old, fresh = migrated(v2_path), migrated(tmp_path / "fresh.db")
    assert structure(old._conn) == structure(fresh._conn)
    assert not (tmp_path / "fresh.db.bak-v2").exists()
    cols = lambda t: {r[1] for r in fresh._conn.execute(f"PRAGMA table_info({t})")}
    assert {"prompt", "input_finding_ids", "error"} <= cols("attempts")
    assert cols("commits") == {"attempt_id", "sha", "parent", "task_id", "subject", "agent_name", "files",
                               "files_omitted", "diff",
                               "diff_truncated", "created_at"}
    assert cols("attempt_events") == {"attempt_id", "seq", "ts", "kind", "tool", "file", "tool_use_id", "payload",
                                      "truncated"}
    old.close(), fresh.close()


def test_new_columns_round_trip(tmp_path):
    from agent_orchestrator.models import (
        FindingIn, Outcome, Project, Severity, StepResult, Task, TaskState, Transition,
    )

    db = migrated(tmp_path / "n.db")
    p = db.save_project(Project(name="a", repo="r", remote_url="u", sandbox_ro_paths=["/opt/uv"],
                                secret_exceptions=["AKIA-test"]))
    assert (p.sandbox_ro_paths, p.secret_exceptions) == (["/opt/uv"], ["AKIA-test"])
    p = db.save_project(p.model_copy(update={"sandbox_ro_paths": []}))
    assert (p.sandbox_ro_paths, p.secret_exceptions) == ([], ["AKIA-test"])
    t = db.add_task(Task(project_id=p.id, title="t", description="d", acceptance_criteria=["a"], tainted=True))
    assert t.tainted is True and db.update_task(t.id, tainted=False).tainted is False
    a = db.start_attempt(t.id, Step.SECURITY, None)
    finding = FindingIn(severity=Severity.high, scenario="s", title="x", category="injection")
    db.finish_step(a.id, StepResult(outcome=Outcome.crash, summary="partial", error="boom", findings=[finding]),
                   Transition(new_state=TaskState.DEV, returns=0, crashes=1), {})
    got = db.get_attempt(a.id)
    assert (got.summary, got.error) == ("partial", "boom")
    assert db.list_findings(t.id)[0].category == db.task_errors(t.id)[0].category == "injection"
    assert json.loads(db._conn.execute("SELECT sandbox_ro_paths FROM projects").fetchone()[0]) == []
    db.close()


def test_tasks_past_review_go_back_to_security(v2_path):
    """Code that never saw the SECURITY step must not be published after the upgrade."""
    c = sqlite3.connect(v2_path)
    for tid, state, step in ((2, "PUBLISH", None), (3, "QA", None), (4, "BLOCKED", "PUBLISH"), (5, "BLOCKED", "DEV"),
                             (6, "HUMAN", None)):
        c.execute(
            "INSERT INTO tasks(id, project_id, title, description, acceptance_criteria, state, blocked_step,"
            " created_at, updated_at) VALUES (?, 1, 'T', 'd', '[\"ok\"]', ?, ?, ?, ?)", (tid, state, step, TS, TS))
    c.commit()
    c.close()
    db = migrated(v2_path)
    got = {t.id: (t.state.value, t.blocked_step and t.blocked_step.value) for t in db.list_tasks()}
    assert got == {1: ("REVIEW", None), 2: ("SECURITY", None), 3: ("SECURITY", None), 4: ("BLOCKED", "SECURITY"),
                   5: ("BLOCKED", "DEV"), 6: ("HUMAN", None)}
