"""Schema versioning: creates a fresh database, upgrades a schema-2 file, refuses anything else."""

from __future__ import annotations

import json
import os
import sqlite3
from importlib import resources
from pathlib import Path

SCHEMA_VERSION = 3


class SchemaError(RuntimeError):
    """The database file has a schema this version of the service cannot use."""


# Frozen: this is what schema 3 added. Later schema changes get their own migration.
_V2_TO_V3 = (
    "ALTER TABLE projects ADD COLUMN sandbox_ro_paths TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE projects ADD COLUMN secret_exceptions TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE tasks ADD COLUMN tainted INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE attempts ADD COLUMN prompt TEXT",
    "ALTER TABLE attempts ADD COLUMN input_finding_ids TEXT",
    "ALTER TABLE attempts ADD COLUMN error TEXT",
    "ALTER TABLE findings ADD COLUMN category TEXT",
    "ALTER TABLE findings ADD COLUMN origin_file TEXT",
    """CREATE TABLE commits (
        attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
        sha TEXT NOT NULL,
        parent TEXT NOT NULL,
        task_id INTEGER NOT NULL REFERENCES tasks(id),
        subject TEXT NOT NULL,
        agent_name TEXT NOT NULL,
        files TEXT NOT NULL,
        files_omitted INTEGER NOT NULL DEFAULT 0,
        diff TEXT NOT NULL,
        diff_truncated INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX commits_sha ON commits(sha)",
    "CREATE INDEX commits_task ON commits(task_id)",
    """CREATE TABLE attempt_events (
        attempt_id INTEGER NOT NULL REFERENCES attempts(id),
        seq INTEGER NOT NULL,
        ts TEXT NOT NULL,
        kind TEXT NOT NULL,
        tool TEXT,
        file TEXT,
        tool_use_id TEXT,
        payload TEXT NOT NULL,
        truncated INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (attempt_id, seq)
    )""",
)


def _version(conn: sqlite3.Connection) -> int | None:
    """The file's schema version; None for an empty database."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables:
        return None
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() if "meta" in tables else None
    try:
        return int(row[0])  # type: ignore[index]
    except (TypeError, ValueError):
        raise SchemaError("файл базы не похож на базу оркестратора: версия схемы не читается") from None


def _backup(conn: sqlite3.Connection, path: Path, version: int) -> None:
    """A complete copy next to the database (including rows still in the WAL), readable by the owner only."""
    target = path.with_name(f"{path.name}.bak-v{version}")
    tmp = path.with_name(f"{path.name}.bak-v{version}.tmp")
    tmp.unlink(missing_ok=True)
    os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        copy = sqlite3.connect(tmp)
        try:
            conn.backup(copy)
        finally:
            copy.close()
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _with_security(steps: list[str]) -> list[str]:
    if "SECURITY" in steps:
        return steps
    at = next((i for i, s in enumerate(steps) if s in ("QA", "PUBLISH")), len(steps))
    return [*steps[:at], "SECURITY", *steps[at:]]


def _v2_to_v3(conn: sqlite3.Connection) -> None:
    for statement in _V2_TO_V3:
        conn.execute(statement)
    for pid, steps in conn.execute("SELECT id, enabled_steps FROM projects").fetchall():
        conn.execute("UPDATE projects SET enabled_steps=? WHERE id=?", (json.dumps(_with_security(json.loads(steps))), pid))
    # unpublished code that was already past REVIEW has not been through SECURITY
    conn.execute("UPDATE tasks SET state='SECURITY' WHERE state IN ('QA', 'PUBLISH')")
    conn.execute("UPDATE tasks SET blocked_step='SECURITY' WHERE state='BLOCKED' AND blocked_step IN ('QA', 'PUBLISH')")
    conn.execute("UPDATE meta SET value='3' WHERE key='schema_version'")


def migrate(conn: sqlite3.Connection, path: Path) -> None:
    """Bring the database at `path`, open as `conn` (autocommit mode), to SCHEMA_VERSION; all or nothing."""
    version = _version(conn)
    if version == SCHEMA_VERSION:
        return
    if version is not None and version != 2:
        raise SchemaError(f"база данных имеет схему {version}, эта версия сервиса понимает только 2 и {SCHEMA_VERSION}")
    if version == 2:
        _backup(conn, path, version)
    try:
        if version is None:
            sql = (resources.files("agent_orchestrator") / "db" / "schema.sql").read_text("utf-8")
            conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\nCOMMIT;")
        else:
            conn.execute("BEGIN IMMEDIATE")
            if _version(conn) == 2:  # another process may have migrated it while we waited for the lock
                _v2_to_v3(conn)
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
