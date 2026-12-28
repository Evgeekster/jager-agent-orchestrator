import sqlite3
from importlib import resources

import pytest


def conn():
    sql = (resources.files("agent_orchestrator") / "db" / "schema.sql").read_text("utf-8")
    c = sqlite3.connect(":memory:")
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(sql)
    return c


def test_schema_executes_and_is_idempotent():
    c = conn()
    names = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
    assert {"projects", "checks", "agents", "tasks", "attempts", "logs", "findings", "outbox", "meta", "commits", "attempt_events"} <= names
    assert c.execute("select value from meta where key='schema_version'").fetchone()[0] == "3"
    c.executescript((resources.files("agent_orchestrator") / "db" / "schema.sql").read_text("utf-8"))
    assert c.execute("select count(*) from meta").fetchone()[0] == 1


def test_one_active_agent_per_role():
    c = conn()
    c.execute(
        "insert into projects(name, repo, remote_url, enabled_steps, protected_paths)"
        " values('p','r','u','[]','[]')"
    )
    ins = (
        "insert into agents(project_id,name,role,model,prompt,allowed_tools,active)"
        " values(1,?,'dev','m','p','[]',?)"
    )
    c.execute(ins, ("a", 1))
    c.execute(ins, ("b", 0))
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(ins, ("c", 1))


def test_attribution_columns_and_fk():
    c = conn()
    cols = lambda t: {r[1] for r in c.execute(f"pragma table_info({t})")}
    assert {"base_sha", "commit_sha"} <= cols("attempts")
    assert {
        "detail", "introduced_commit", "introduced_attempt_id", "attribution", "snippet", "commit_subject",
    } <= cols("findings")
    idx = {r[1] for r in c.execute("pragma index_list(findings)")}
    assert any(
        [r[2] for r in c.execute(f"pragma index_info({i})")] == ["introduced_attempt_id"] for i in idx
    )
    c.execute("insert into projects(name,repo,remote_url,enabled_steps,protected_paths) values('p','r','u','[]','[]')")
    c.execute(
        "insert into tasks(project_id,title,description,acceptance_criteria,created_at,updated_at)"
        " values(1,'t','d','[]','x','x')"
    )
    c.execute(
        "insert into attempts(task_id,step,number,status,started_at) values(1,'DEV',1,'running','x')"
    )
    ins = (
        "insert into findings(task_id,attempt_id,severity,scenario,title,introduced_attempt_id)"
        " values(1,1,'high','s','t',?)"
    )
    c.execute(ins, (None,))
    c.execute(ins, (1,))
    assert c.execute("select attribution from findings").fetchone()[0] == "unknown"
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(ins, (99,))
