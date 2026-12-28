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
    assert {"projects", "checks", "agents", "tasks", "attempts", "logs", "findings", "outbox", "meta"} <= names
    assert c.execute("select value from meta where key='schema_version'").fetchone()[0] == "1"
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
