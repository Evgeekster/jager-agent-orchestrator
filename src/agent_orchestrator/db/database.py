"""SQLite persistence: sync sqlite3 behind a lock, returning pydantic models."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any

from ..models import (
    Agent,
    AgentSnapshot,
    Attempt,
    AttemptStatus,
    Attribution,
    AttributionKind,
    Check,
    ErrorReport,
    Finding,
    FindingIn,
    FindingStatus,
    LogLine,
    LogStream,
    OutboxMessage,
    Project,
    Role,
    Severity,
    Step,
    StepResult,
    Task,
    TaskState,
    Transition,
    utcnow,
)

from .history import EVENT_CAP_BYTES, TEXT_MAX_BYTES, HistoryStore, bounded_finding, cut_marked, sane_cost
from .migrations import migrate

LOG_CAP_BYTES = 5 * 1024 * 1024
LOG_TRUNCATED_TEXT = "лог обрезан: превышен лимит 5 МБ"

# Everything but the prompt and its input findings: they can be large and only `attempt_detail` needs them.
_ATTEMPT_COLUMNS = ", ".join(Attempt.model_fields)

_TASK_JSON = {"acceptance_criteria"}
_TASK_BOOL = {"paused"}
_TASK_UPDATABLE = set(Task.model_fields) - {"id", "waiting_reason", "waiting_until"}


def _now() -> str:
    return utcnow().isoformat()


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _enc(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return _iso(value)
    if isinstance(value, bool):
        return int(value)
    return value


def _marks(n: int) -> str:
    return ",".join("?" * n)


_ERROR_SELECT = """
SELECT f.id AS finding_id, f.severity, f.title, f.scenario, f.detail, f.file, f.line, f.snippet,
       f.attribution, f.introduced_commit, f.commit_subject, f.introduced_attempt_id,
       ia.step AS introduced_step, ia.number AS introduced_attempt_number,
       json_extract(ia.agent_snapshot, '$.name') AS introduced_agent_name,
       json_extract(ia.agent_snapshot, '$.role') AS introduced_agent_role,
       json_extract(ia.agent_snapshot, '$.model') AS introduced_agent_model,
       fa.id AS attempt_id, fa.step AS attempt_step, fa.number AS attempt_number,
       json_extract(fa.agent_snapshot, '$.name') AS attempt_agent_name,
       f.status, f.category, f.origin_file, f.task_id, t.title AS task_title
FROM findings f
JOIN tasks t ON t.id = f.task_id
JOIN attempts fa ON fa.id = f.attempt_id
LEFT JOIN attempts ia ON ia.id = f.introduced_attempt_id
"""


class Database(HistoryStore):
    """`redact` is applied to every text a step hands over (prompts, logs, events, findings, errors, diffs) before
    the store cuts, saves or returns it. A caller that cuts text itself must redact first: half a token is not
    recognised any more."""

    def __init__(
        self, path: str | Path, log_cap_bytes: int = LOG_CAP_BYTES, *, redact: Callable[[str], str],
        event_cap_bytes: int = EVENT_CAP_BYTES,
    ) -> None:
        self._path = Path(path)
        self._log_cap_bytes = log_cap_bytes
        self._event_cap_bytes = event_cap_bytes
        self._redact = redact
        self._lock = threading.RLock()
        self._make_private()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA journal_mode=WAL")
        # attempt_id -> [bytes written, truncated]
        self._log_state: dict[int, list[Any]] = {}
        self._event_state = {}

    def _make_private(self) -> None:
        """Prompts, code and agents' output are the owner's only. SQLite gives -wal and -shm the mode of the file."""
        with contextlib.suppress(OSError):  # whatever is wrong with the path, sqlite reports it better
            # An existing file is not opened: closing it would drop the locks of another connection in this process.
            with contextlib.suppress(FileExistsError):
                os.close(os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            os.chmod(self._path, 0o600)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def migrate(self) -> None:
        with self._lock:
            migrate(self._conn, self._path)

    # ---- plumbing ----

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _all(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def _exec(self, sql: str, params: Sequence[Any] = ()) -> None:
        with self._tx() as c:
            c.execute(sql, params)

    # ---- row -> model ----

    @staticmethod
    def _project(r: sqlite3.Row) -> Project:
        d = dict(r)
        for key in ("enabled_steps", "protected_paths", "sandbox_ro_paths", "secret_exceptions"):
            d[key] = json.loads(d[key])
        return Project.model_validate(d)

    @staticmethod
    def _agent(r: sqlite3.Row) -> Agent:
        d = dict(r)
        d["allowed_tools"] = json.loads(d["allowed_tools"])
        d["disallowed_tools"] = json.loads(d["disallowed_tools"])
        return Agent.model_validate(d)

    @staticmethod
    def _task(r: sqlite3.Row) -> Task:
        d = dict(r)
        d["acceptance_criteria"] = json.loads(d["acceptance_criteria"])
        return Task.model_validate(d)

    @staticmethod
    def _attempt(r: sqlite3.Row) -> Attempt:
        d = dict(r)
        snap = d.pop("agent_snapshot")
        d["agent_snapshot"] = json.loads(snap) if snap else None
        return Attempt.model_validate(d)

    @staticmethod
    def _finding(r: sqlite3.Row) -> Finding:
        d = dict(r)
        d["attribution"] = Attribution(
            kind=d.pop("attribution"),
            commit=d.pop("introduced_commit"),
            commit_subject=d.pop("commit_subject"),
            attempt_id=d.pop("introduced_attempt_id"),
            snippet=d.pop("snippet"),
            origin_file=d.pop("origin_file"),
        )
        return Finding.model_validate(d)

    # ---- projects ----

    def save_project(self, project: Project) -> Project:
        values = (
            project.name, project.repo, project.remote_url, project.base_branch,
            json.dumps([s.value for s in project.enabled_steps]),
            json.dumps(project.protected_paths), project.max_returns,
            project.notify_channel, int(project.archived),
            json.dumps(project.sandbox_ro_paths), json.dumps(project.secret_exceptions),
        )
        with self._tx() as c:
            if project.id is None:
                pid = c.execute(
                    "INSERT INTO projects(name, repo, remote_url, base_branch, enabled_steps, protected_paths,"
                    " max_returns, notify_channel, archived, sandbox_ro_paths, secret_exceptions) VALUES (?,?,?,?,?,?,?,?,?,?,?)", values,
                ).lastrowid
            else:
                pid = project.id
                c.execute(
                    "UPDATE projects SET name=?, repo=?, remote_url=?, base_branch=?, enabled_steps=?,"
                    " protected_paths=?, max_returns=?, notify_channel=?, archived=?, sandbox_ro_paths=?,"
                    " secret_exceptions=? WHERE id=?",
                    (*values, pid),
                )
        return self.get_project(pid)  # type: ignore[return-value]

    def get_project(self, project_id: int) -> Project | None:
        r = self._one("SELECT * FROM projects WHERE id=?", (project_id,))
        return self._project(r) if r else None

    def list_projects(self, include_archived: bool = False) -> list[Project]:
        sql = "SELECT * FROM projects" + ("" if include_archived else " WHERE archived=0") + " ORDER BY id"
        return [self._project(r) for r in self._all(sql)]

    def archive_project(self, project_id: int) -> None:
        self._exec("UPDATE projects SET archived=1 WHERE id=?", (project_id,))

    def save_checks(self, project_id: int, checks: Sequence[Check]) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM checks WHERE project_id=?", (project_id,))
            c.executemany(
                "INSERT INTO checks(project_id, position, name, command, timeout_s) VALUES (?,?,?,?,?)",
                [(project_id, k.position, k.name, k.command, k.timeout_s) for k in checks],
            )

    def list_checks(self, project_id: int) -> list[Check]:
        rows = self._all("SELECT * FROM checks WHERE project_id=? ORDER BY position, id", (project_id,))
        return [Check.model_validate(dict(r)) for r in rows]

    # ---- agents ----

    def save_agent(self, agent: Agent) -> Agent:
        values = (
            agent.project_id, agent.name, agent.role.value, agent.cli, agent.model, agent.prompt,
            json.dumps(agent.allowed_tools), json.dumps(agent.disallowed_tools), agent.timeout_s,
            int(agent.active),
        )
        with self._tx() as c:
            if agent.active:
                c.execute(
                    "UPDATE agents SET active=0 WHERE project_id=? AND role=? AND active=1 AND id<>?",
                    (agent.project_id, agent.role.value, agent.id if agent.id is not None else -1),
                )
            if agent.id is None:
                aid = c.execute(
                    "INSERT INTO agents(project_id, name, role, cli, model, prompt, allowed_tools,"
                    " disallowed_tools, timeout_s, active) VALUES (?,?,?,?,?,?,?,?,?,?)", values,
                ).lastrowid
            else:
                aid = agent.id
                c.execute(
                    "UPDATE agents SET project_id=?, name=?, role=?, cli=?, model=?, prompt=?, allowed_tools=?,"
                    " disallowed_tools=?, timeout_s=?, active=? WHERE id=?", (*values, aid),
                )
        return self._agent(self._one("SELECT * FROM agents WHERE id=?", (aid,)))  # type: ignore[arg-type]

    def list_agents(self, project_id: int) -> list[Agent]:
        return [self._agent(r) for r in self._all("SELECT * FROM agents WHERE project_id=? ORDER BY id", (project_id,))]

    def active_agent(self, project_id: int, role: Role) -> Agent | None:
        r = self._one("SELECT * FROM agents WHERE project_id=? AND role=? AND active=1", (project_id, role.value))
        return self._agent(r) if r else None

    # ---- tasks ----

    def add_task(self, task: Task) -> Task:
        with self._tx() as c:
            tid = c.execute(
                "INSERT INTO tasks(project_id, title, description, acceptance_criteria, state, paused, returns,"
                " crashes, branch, base_commit, head_commit, pr_url, cost_usd, blocked_reason, blocked_step,"
                " created_at, updated_at, tainted) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (task.project_id, task.title, task.description, json.dumps(task.acceptance_criteria),
                 task.state.value, int(task.paused), task.returns, task.crashes, task.branch, task.base_commit,
                 task.head_commit, task.pr_url, task.cost_usd, task.blocked_reason,
                 _enc(task.blocked_step), _iso(task.created_at), _iso(task.updated_at),
                 int(task.tainted)),
            ).lastrowid
        return self.get_task(tid)  # type: ignore[return-value]

    def get_task(self, task_id: int) -> Task | None:
        r = self._one("SELECT * FROM tasks WHERE id=?", (task_id,))
        return self._task(r) if r else None

    def list_tasks(self, project_id: int | None = None, state: TaskState | None = None) -> list[Task]:
        where, params = [], []
        if project_id is not None:
            where.append("project_id=?")
            params.append(project_id)
        if state is not None:
            where.append("state=?")
            params.append(_enc(state))
        sql = "SELECT * FROM tasks" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY CASE WHEN state IN ('BLOCKED','HUMAN') THEN 0 ELSE 1 END, id"
        return [self._task(r) for r in self._all(sql, params)]

    def next_runnable_task(self, exclude: Sequence[int] = ()) -> Task | None:
        r = self._one(
            "SELECT t.* FROM tasks t JOIN projects p ON p.id = t.project_id"
            " WHERE t.paused=0 AND t.state NOT IN ('HUMAN','BLOCKED') AND p.archived=0"
            f" AND t.id NOT IN ({_marks(len(exclude))}) ORDER BY t.id LIMIT 1", tuple(exclude)
        )
        return self._task(r) if r else None

    @staticmethod
    def _apply_task_fields(c: sqlite3.Connection, task_id: int, fields: dict[str, Any]) -> None:
        unknown = set(fields) - _TASK_UPDATABLE
        if unknown:
            raise ValueError(f"unknown task fields: {sorted(unknown)}")
        fields = {**fields, "updated_at": utcnow()}
        sets = ", ".join(f"{k}=?" for k in fields)
        vals = [json.dumps(v) if k in _TASK_JSON else _enc(v) for k, v in fields.items()]
        c.execute(f"UPDATE tasks SET {sets} WHERE id=?", (*vals, task_id))

    def update_task(self, task_id: int, **fields: Any) -> Task:
        with self._tx() as c:
            self._apply_task_fields(c, task_id, fields)
        task = self.get_task(task_id)
        if task is None:
            raise KeyError(task_id)
        return task

    # ---- attempts ----

    def start_attempt(self, task_id: int, step: Step, agent: Agent | None) -> Attempt:
        snap = json.dumps(AgentSnapshot.from_agent(agent).model_dump(mode="json")) if agent else None
        with self._tx() as c:
            n = c.execute(
                "SELECT COALESCE(MAX(number), 0) FROM attempts WHERE task_id=? AND step=?", (task_id, step.value)
            ).fetchone()[0]
            aid = c.execute(
                "INSERT INTO attempts(task_id, agent_id, step, number, status, started_at, agent_snapshot)"
                " VALUES (?,?,?,?,?,?,?)",
                (task_id, agent.id if agent else None, step.value, n + 1, AttemptStatus.running.value, _now(), snap),
            ).lastrowid
        return self.get_attempt(aid)  # type: ignore[return-value]

    def get_attempt(self, attempt_id: int) -> Attempt | None:
        r = self._one(f"SELECT {_ATTEMPT_COLUMNS} FROM attempts WHERE id=?", (attempt_id,))
        return self._attempt(r) if r else None

    def list_attempts(self, task_id: int) -> list[Attempt]:
        rows = self._all(f"SELECT {_ATTEMPT_COLUMNS} FROM attempts WHERE task_id=? ORDER BY id", (task_id,))
        return [self._attempt(r) for r in rows]

    def running_attempts(self) -> list[Attempt]:
        rows = self._all(f"SELECT {_ATTEMPT_COLUMNS} FROM attempts WHERE status=? ORDER BY id", (AttemptStatus.running.value,))
        return [self._attempt(r) for r in rows]

    def interrupt_attempt(self, attempt_id: int) -> None:
        self._exec("UPDATE attempts SET status=?, finished_at=? WHERE id=?",
                   (AttemptStatus.interrupted.value, _now(), attempt_id))

    def set_attempt_commits(self, attempt_id: int, base_sha: str | None, commit_sha: str | None) -> None:
        self._exec("UPDATE attempts SET base_sha=?, commit_sha=? WHERE id=?", (base_sha, commit_sha, attempt_id))

    # ---- step commit ----

    def finish_step(
        self, attempt_id: int, result: StepResult, transition: Transition, task_updates: dict[str, Any]
    ) -> Task:
        """Finish an attempt, store its findings and commit, move the task and enqueue notifications atomically."""
        result, transition = self._scrub_model(result), self._scrub_model(transition)
        findings, cost = [bounded_finding(f) for f in result.findings], sane_cost(result.cost_usd)
        summary = cut_marked(result.summary, TEXT_MAX_BYTES)
        error = cut_marked(result.error, TEXT_MAX_BYTES) if result.error is not None else None
        with self._tx() as c:
            att = c.execute("SELECT task_id, status FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if att is None:
                raise KeyError(attempt_id)
            if att["status"] != AttemptStatus.running.value:
                raise ValueError(f"attempt {attempt_id} is {att['status']}, not running")
            task_id = att["task_id"]
            c.execute(
                "UPDATE attempts SET status=?, outcome=?, summary=?, error=?, cost_usd=?, finished_at=? WHERE id=?",
                (AttemptStatus.finished.value, result.outcome.value, summary, error,
                 cost, _now(), attempt_id),
            )
            for f in findings:
                self._insert_finding(c, task_id, attempt_id, f)
            if result.commit is not None:
                self._insert_commit(c, attempt_id, result.commit)
            row = c.execute("SELECT title, cost_usd, pr_url FROM tasks WHERE id=?", (task_id,)).fetchone()
            fields: dict[str, Any] = {
                "state": transition.new_state,
                "returns": transition.returns,
                "crashes": transition.crashes,
                "blocked_reason": transition.blocked_reason,
                "blocked_step": transition.blocked_step,
                "cost_usd": row["cost_usd"] + cost,
            }
            fields.update(task_updates)
            self._apply_task_fields(c, task_id, fields)
            pr_url = fields.get("pr_url") or result.pr_url or row["pr_url"]
            for event in transition.events:
                if event == "critical_finding":
                    for f in findings:
                        if f.severity == Severity.critical:
                            self._insert_outbox(c, task_id, event, self._critical_text(c, task_id, f))
                elif event == "pr_ready":
                    self._insert_outbox(c, task_id, event, f"PR готов: {row['title']} {pr_url or ''}".rstrip())
                elif event == "blocked":
                    self._insert_outbox(
                        c, task_id, event, f"Задача #{task_id} в BLOCKED: {transition.blocked_reason or ''}".rstrip()
                    )
                else:
                    self._insert_outbox(c, task_id, event, f"Задача #{task_id}: {event}")
        return self.get_task(task_id)  # type: ignore[return-value]

    @staticmethod
    def _insert_finding(c: sqlite3.Connection, task_id: int, attempt_id: int, f: FindingIn) -> None:
        a = f.attribution or Attribution(kind=AttributionKind.unknown)
        c.execute(
            "INSERT INTO findings(task_id, attempt_id, severity, file, line, scenario, title, status, detail,"
            " introduced_commit, introduced_attempt_id, attribution, snippet, commit_subject, category,"
            " origin_file) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, attempt_id, f.severity.value, f.file, f.line, f.scenario, f.title,
             FindingStatus.open.value, f.detail, a.commit, a.attempt_id, a.kind.value, a.snippet, a.commit_subject,
             f.category, a.origin_file),
        )

    @staticmethod
    def _critical_text(c: sqlite3.Connection, task_id: int, f: FindingIn) -> str:
        text = f"Критичное замечание в задаче #{task_id}: {f.title}"
        where = None
        if f.file:
            where = f"{f.file}:{f.line}" if f.line is not None else f.file
        a = f.attribution
        known = a is not None and a.kind in (AttributionKind.blame, AttributionKind.checked_commit) and a.commit
        if not known:
            return f"{text} — {where}" if where else text
        agent = None
        if a.attempt_id is not None:
            r = c.execute(
                "SELECT json_extract(agent_snapshot, '$.name') FROM attempts WHERE id=?", (a.attempt_id,)
            ).fetchone()
            agent = r[0] if r else None
        tail = f"коммит {a.commit[:7]}" + (f" агента {agent}" if agent else "")
        return f"{text} — {where}, {tail}" if where else f"{text} — {tail}"

    def _insert_outbox(self, c: sqlite3.Connection, task_id: int | None, event: str, text: str) -> None:
        c.execute(
            "INSERT INTO outbox(task_id, event, text, created_at) VALUES (?,?,?,?)", (task_id, event, text, _now())
        )

    # ---- findings / errors ----

    def list_findings(self, task_id: int, status: FindingStatus | None = None) -> list[Finding]:
        sql, params = "SELECT * FROM findings WHERE task_id=?", [task_id]
        if status is not None:
            sql += " AND status=?"
            params.append(status.value)
        return [self._finding(r) for r in self._all(sql + " ORDER BY id", params)]

    def set_findings_status(self, ids: Sequence[int], status: FindingStatus) -> None:
        if not ids:
            return
        self._exec(f"UPDATE findings SET status=? WHERE id IN ({_marks(len(ids))})", (status.value, *ids))

    def hide_line(self, task_id: int, line: str) -> None:
        """Mask one line of code in the stored diffs and prompts of a task, whatever its sign. Logs and recorded
        actions are not searched: there it can be inside any text."""
        line = self._redact(line)
        if len(line.strip()) < 4:  # says nothing, and is everywhere
            return

        def hidden(text: str) -> str:
            return "\n".join(ln[:1] + "***" if ln[1:] == line else ln for ln in text.split("\n"))

        with self._tx() as c:
            for table, column in (("commits", "diff"), ("attempts", "prompt")):
                rows = c.execute(
                    f"SELECT rowid, {column} FROM {table} WHERE task_id=? AND instr({column}, ?)", (task_id, line)
                ).fetchall()
                for rowid, text in rows:
                    c.execute(f"UPDATE {table} SET {column}=? WHERE rowid=?", (hidden(text), rowid))

    def _errors(self, where: str, params: Sequence[Any], order: str = "f.id DESC") -> list[ErrorReport]:
        """Newest first by default."""
        rows = self._all(f"{_ERROR_SELECT} WHERE {where} ORDER BY {order}", params)
        return [ErrorReport.model_validate(dict(r)) for r in rows]

    def task_errors(self, task_id: int) -> list[ErrorReport]:
        return self._errors("f.task_id=?", (task_id,))

    def errors_by_agent(self, project_id: int, agent_name: str) -> list[ErrorReport]:
        """Proven ones only: a failed check without a culprit is not this agent's error."""
        return self._errors(
            "t.project_id=? AND f.attribution='blame' AND json_extract(ia.agent_snapshot, '$.name')=?",
            (project_id, agent_name),
        )

    # ---- logs ----

    def _log_bytes(self, c: sqlite3.Connection, attempt_id: int) -> list[Any]:
        st = self._log_state.get(attempt_id)
        if st is None:
            n = c.execute(
                "SELECT COALESCE(SUM(LENGTH(CAST(text AS BLOB))), 0) FROM logs WHERE attempt_id=?", (attempt_id,)
            ).fetchone()[0]
            cut = c.execute(
                "SELECT 1 FROM logs WHERE attempt_id=? AND stream=? AND text=?",
                (attempt_id, LogStream.system.value, LOG_TRUNCATED_TEXT),
            ).fetchone()
            st = self._log_state[attempt_id] = [n, cut is not None]
        return st

    def append_log(self, attempt_id: int, stream: LogStream, text: str) -> LogLine | None:
        text = self._scrub(text)
        with self._tx() as c:
            st = self._log_bytes(c, attempt_id)
            if st[1]:
                return None
            size = len(text.encode("utf-8"))
            truncating = st[0] + size > self._log_cap_bytes
            if truncating:
                stream, text, size = LogStream.system, LOG_TRUNCATED_TEXT, len(LOG_TRUNCATED_TEXT.encode("utf-8"))
            seq = c.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM logs WHERE attempt_id=?", (attempt_id,)).fetchone()[0]
            ts = utcnow()
            c.execute(
                "INSERT INTO logs(attempt_id, seq, ts, stream, text) VALUES (?,?,?,?,?)",
                (attempt_id, seq, _iso(ts), stream.value, text),
            )
            st[0] += size
            if truncating:
                st[1] = True
                return None
        return LogLine(attempt_id=attempt_id, seq=seq, ts=ts, stream=stream, text=text)

    def read_log(self, attempt_id: int, from_seq: int, limit: int) -> list[LogLine]:
        rows = self._all(
            "SELECT * FROM logs WHERE attempt_id=? AND seq>=? ORDER BY seq LIMIT ?", (attempt_id, from_seq, limit)
        )
        return [LogLine.model_validate(dict(r)) for r in rows]

    def purge_logs(self, now: datetime, retention_days: int) -> None:
        """Forget old logs and agent actions of tasks waiting for a person; prompts, commits and findings stay."""
        cutoff = _iso(now - timedelta(days=retention_days))
        old = ("SELECT a.id FROM attempts a JOIN tasks t ON t.id = a.task_id"
               " WHERE t.state IN ('HUMAN','BLOCKED') AND a.finished_at IS NOT NULL AND a.finished_at < ?")
        with self._tx() as c:
            ids = [r[0] for r in c.execute(old, (cutoff,))]
            for table in ("logs", "attempt_events"):
                c.execute(f"DELETE FROM {table} WHERE attempt_id IN ({old})", (cutoff,))
        for i in ids:
            self._log_state.pop(i, None)
            self._event_state.pop(i, None)

    # ---- outbox ----

    def enqueue(self, task_id: int | None, event: str, text: str) -> None:
        with self._tx() as c:
            self._insert_outbox(c, task_id, event, text)

    def pending_outbox(self, limit: int, after_id: int = 0) -> list[OutboxMessage]:
        rows = self._all(
            "SELECT * FROM outbox WHERE sent_at IS NULL AND id>? ORDER BY id LIMIT ?", (after_id, limit)
        )
        return [OutboxMessage.model_validate(dict(r)) for r in rows]

    def mark_sent(self, message_id: int) -> None:
        self._exec("UPDATE outbox SET sent_at=? WHERE id=?", (_now(), message_id))
