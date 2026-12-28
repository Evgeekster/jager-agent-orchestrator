"""History part of `Database`: exact prompts, agent actions and commits with their diffs.

Every agent-made text goes through `Database._scrub` (redaction first) before it is cut to size and stored.
"""

from __future__ import annotations

import base64
import binascii
import json
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from enum import Enum
from typing import Any, TypeVar

from pydantic import BaseModel

from ..history.events import NAME_MAX, SERVICE, resolve_file
from ..models import (
    AttemptDetail,
    AttemptEvent,
    AttemptEventIn,
    AttributionKind,
    CommitDetail,
    CommitFile,
    CommitRecord,
    ErrorContext,
    ErrorReport,
    EventKind,
    FindingIn,
    HistoryItem,
    HistoryKind,
    Severity,
)

DIFF_MAX_BYTES = 2 * 1024 * 1024
EVENT_MAX_BYTES = 256 * 1024
EVENT_CAP_BYTES = 20 * 1024 * 1024  # per attempt
EVENTS_MAX = 20_000  # per attempt
EVENTS_TRUNCATED_TEXT = "запись действий остановлена: превышен лимит попытки (20 МБ или 20 000 действий)"
EVENT_OVERHEAD = 100  # what a row costs besides its texts: a flood of empty events must hit the cap too
# No model reads more than this; without a limit one prompt could make every reply that carries it too large.
PROMPT_MAX_BYTES = 4 * 1024 * 1024
PROMPT_MAX_WIRE_BYTES = 16 * 1024 * 1024  # as JSON; only a prompt full of control characters gets there
INPUT_FINDINGS_MAX = 200
INPUT_FINDINGS_MAX_BYTES = 4 * 1024 * 1024  # as JSON
TASK_ERRORS_MAX = 500
TASK_ERRORS_MAX_BYTES = 16 * 1024 * 1024  # as JSON
FILES_MAX_BYTES = 1024 * 1024  # JSON of one commit's file list
TEXT_MAX_BYTES = 64 * 1024  # summary, error, scenario
TITLE_MAX_BYTES = 2000
PATH_MAX_BYTES = 4096
CATEGORY_MAX_BYTES = 200
LINE_MAX = 2**31 - 1
COST_MAX = 1e6
CUT_MARK = "… [обрезано]"
EVENT_PAGE_MAX_BYTES = 8 * 1024 * 1024  # of JSON on the wire
CONTEXT_MAX_BYTES = 60 * 1024 * 1024  # the same, for a whole ErrorContext
CONTEXT_MAX_EVENTS = 100
HISTORY_TITLE_MAX = 500  # characters

_COMMIT_COLUMNS = ", ".join(f for f in CommitRecord.model_fields if f != "replaced")
_EVENT_TEXTS = ("payload", "file", "tool", "tool_use_id")  # every column whose size the agent controls
_EVENT_SIZE = " + ".join(f"LENGTH(CAST(COALESCE({c}, '') AS BLOB))" for c in _EVENT_TEXTS) + " + ?"

# Sort keys only, so a page never reads diffs and prompts of the rows it skips. All three kinds are dated by the end
# of their attempt: new rows always sort above the ones already shown.
_HISTORY_KEYS = """
SELECT a.finished_at AS ts, 'commit' AS kind, c.attempt_id AS id, a.id AS attempt_id, a.task_id AS task_id,
       c.agent_name AS agent, 0 AS security
FROM commits c JOIN attempts a ON a.id = c.attempt_id
UNION ALL
SELECT a.finished_at, 'finding', f.id, a.id, a.task_id,
       CASE WHEN f.attribution = 'blame' THEN json_extract(ia.agent_snapshot, '$.name') END,
       a.step = 'SECURITY' OR f.category IS NOT NULL
FROM findings f JOIN attempts a ON a.id = f.attempt_id LEFT JOIN attempts ia ON ia.id = f.introduced_attempt_id
UNION ALL
SELECT a.finished_at, 'crash', a.id, a.id, a.task_id, json_extract(a.agent_snapshot, '$.name'), 0
FROM attempts a WHERE a.outcome = 'crash'
"""

_HISTORY_SELECT = """
SELECT k.ts, k.kind, k.id, k.attempt_id, k.task_id, k.agent AS agent_name, k.security,
       t.project_id, t.title AS task_title, a.step, c.sha, f.severity, f.file, f.line, f.attribution,
       CASE k.kind WHEN 'commit' THEN c.subject WHEN 'finding' THEN f.title
                   ELSE COALESCE(a.error, a.summary, '') END AS title
FROM ({keys}) k
JOIN attempts a ON a.id = k.attempt_id
JOIN tasks t ON t.id = k.task_id
LEFT JOIN commits c ON k.kind = 'commit' AND c.attempt_id = k.id
LEFT JOIN findings f ON k.kind = 'finding' AND f.id = k.id
ORDER BY k.ts DESC, k.kind DESC, k.id DESC
"""

M = TypeVar("M", bound=BaseModel)


def cut_utf8(text: str, limit: int) -> tuple[str, bool]:
    """At most `limit` bytes of `text`, never half a character; and whether anything was cut."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, False
    return raw[:limit].decode("utf-8", "ignore"), True


def cut_marked(text: str, limit: int) -> str:
    text, cut = cut_utf8(text, limit)
    return text + CUT_MARK if cut else text


def wire_size(model: BaseModel) -> int:
    return len(model.model_dump_json().encode("utf-8"))


def _fitting(errors: Iterable[ErrorReport], max_bytes: int) -> list[ErrorReport]:
    """The first of them that together take at most `max_bytes` of JSON."""
    kept: list[ErrorReport] = []
    size = 0
    for e in errors:
        size += wire_size(e)
        if size > max_bytes:
            break
        kept.append(e)
    return kept


def _event_size(event: AttemptEvent) -> int:
    """The same number as `_EVENT_SIZE`."""
    return sum(len((getattr(event, c) or "").encode("utf-8")) for c in _EVENT_TEXTS) + EVENT_OVERHEAD


def bounded_finding(f: FindingIn) -> FindingIn:
    """Texts cut to size, and no line that a database or an app would refuse: the finding matters more."""
    def cut(text: str | None, limit: int) -> str | None:
        return text and cut_marked(text, limit)

    a = f.attribution
    return f.model_copy(update={
        "title": cut(f.title, TITLE_MAX_BYTES), "scenario": cut(f.scenario, TEXT_MAX_BYTES),
        "file": cut(f.file, PATH_MAX_BYTES), "category": cut(f.category, CATEGORY_MAX_BYTES),
        "line": f.line if f.line is not None and 1 <= f.line <= LINE_MAX else None,
        "attribution": a and a.model_copy(update={
            "commit_subject": cut(a.commit_subject, TITLE_MAX_BYTES), "origin_file": cut(a.origin_file, PATH_MAX_BYTES),
        }),
    })


def sane_cost(cost: float) -> float:
    """The amount comes from the agent's output: NaN, infinity or nonsense must not break the total."""
    return cost if 0 <= cost <= COST_MAX else 0.0


def _one_line(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _encode_cursor(ts: str, kind: str, row_id: int) -> str:
    return base64.urlsafe_b64encode(json.dumps([ts, kind, row_id]).encode()).decode()


def _decode_cursor(cursor: str) -> tuple[str, str, int]:
    try:
        ts, kind, row_id = json.loads(base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True))
        if type(row_id) is not int or not 0 <= row_id < 2**63 or not isinstance(ts, str):
            raise ValueError(cursor)
        return datetime.fromisoformat(ts).astimezone(UTC).isoformat(), HistoryKind(kind).value, row_id
    except (ValueError, TypeError, OverflowError, RecursionError, binascii.Error):
        raise ValueError("неверный cursor") from None


def _files_json(files: list[CommitFile]) -> tuple[str, int]:
    """The list as JSON, and how many files at its end did not fit."""
    rows: list[dict[str, Any]] = []
    size = 0
    for f in files:
        row = f.model_dump()
        size += len(json.dumps(row, ensure_ascii=False).encode("utf-8")) + 2
        if size > FILES_MAX_BYTES:
            break
        rows.append(row)
    return json.dumps(rows, ensure_ascii=False), len(files) - len(rows)


class HistoryStore:
    """Mixed into `Database`, which provides the connection, the transactions and `_errors`."""

    _redact: Callable[[str], str]
    _event_cap_bytes: int
    _event_state: dict[int, list[Any]]  # attempt_id -> [bytes written, events, recording stopped]

    # ---- text hygiene ----

    def _scrub(self, text: str) -> str:
        """The one place where stored text is redacted; lone surrogates cannot be stored or sent."""
        return self._redact(text).encode("utf-8", "replace").decode("utf-8")

    def _scrub_model(self, model: M) -> M:
        def walk(v: Any) -> Any:
            if isinstance(v, str) and not isinstance(v, Enum):
                return self._scrub(v)
            if isinstance(v, dict):
                return {k: walk(x) for k, x in v.items()}
            return [walk(x) for x in v] if isinstance(v, list) else v

        return type(model).model_validate(walk(model.model_dump()))

    # ---- attempts ----

    def record_prompt(self, attempt_id: int, prompt: str, input_finding_ids: Sequence[int]) -> None:
        prompt = self._scrub(prompt)
        kept, cut = cut_utf8(prompt, PROMPT_MAX_BYTES)
        while len(json.dumps(kept, ensure_ascii=False).encode("utf-8")) > PROMPT_MAX_WIRE_BYTES:
            kept, cut = kept[:len(kept) // 2], True
        if cut:
            total = len(prompt.encode("utf-8"))
            kept += f"\n\n[промпт обрезан: записано {len(kept.encode('utf-8'))} из {total} байт]"
        self._exec("UPDATE attempts SET prompt=?, input_finding_ids=? WHERE id=?",
                   (kept, json.dumps(list(input_finding_ids)), attempt_id))

    def attempt_detail(self, attempt_id: int) -> AttemptDetail | None:
        attempt = self.get_attempt(attempt_id)
        if attempt is None:
            return None
        r = self._one("SELECT prompt, input_finding_ids FROM attempts WHERE id=?", (attempt_id,))
        recorded = json.loads(r["input_finding_ids"] or "[]")
        ids = recorded[:INPUT_FINDINGS_MAX]
        found: dict[int, ErrorReport] = {
            e.finding_id: e
            for e in self._errors("f.id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))
        }
        inputs = _fitting([found[i] for i in ids if i in found], INPUT_FINDINGS_MAX_BYTES)
        return AttemptDetail(**dict(attempt), prompt=r["prompt"], input_findings=inputs,
                             input_findings_omitted=len(recorded) - len(inputs))

    # ---- events ----

    def _event_usage(self, c: sqlite3.Connection, attempt_id: int) -> list[Any]:
        state = self._event_state.get(attempt_id)
        if state is None:
            size, count, stopped = c.execute(
                f"SELECT COALESCE(SUM({_EVENT_SIZE}), 0), COUNT(*), COALESCE(MAX(truncated=1 AND kind='text' AND tool=?), 0)"
                " FROM attempt_events WHERE attempt_id=?",
                (EVENT_OVERHEAD, SERVICE, attempt_id),
            ).fetchone()
            state = self._event_state[attempt_id] = [size, count, bool(stopped)]
        return state

    def append_event(self, attempt_id: int, event: AttemptEventIn) -> AttemptEvent | None:
        """None: the attempt has used up its space; the last stored event says so."""
        stored = self.append_events(attempt_id, [event])
        return stored[0] if stored else None

    def append_events(self, attempt_id: int, events: Sequence[AttemptEventIn]) -> list[AttemptEvent]:
        """Store a batch in one transaction; returns what was stored, which is less once the space is used up."""
        with self._lock:
            if not events or self._event_usage(self._conn, attempt_id)[2]:
                return []  # before any work on the texts: a stopped attempt may still produce a lot of them
        rows = [self._stored_event(attempt_id, e) for e in events]
        stored: list[AttemptEvent] = []
        with self._tx() as c:
            size, count, stopped = self._event_usage(c, attempt_id)
            if stopped:
                return []
            seq = c.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM attempt_events WHERE attempt_id=?", (attempt_id,)
            ).fetchone()[0]
            for e in rows:
                size += _event_size(e)
                if stopped := size > self._event_cap_bytes or count >= EVENTS_MAX:
                    e = AttemptEvent(attempt_id=attempt_id, seq=0, kind=EventKind.text, tool=SERVICE,
                                     payload=EVENTS_TRUNCATED_TEXT, truncated=True)
                count += 1
                e.seq = seq = seq + 1
                c.execute(
                    "INSERT INTO attempt_events(attempt_id, seq, ts, kind, tool, file, tool_use_id, payload, truncated)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (attempt_id, e.seq, e.ts.isoformat(), e.kind.value, e.tool, e.file, e.tool_use_id, e.payload,
                     int(e.truncated)),
                )
                if stopped:
                    break
                stored.append(e)
        self._event_state[attempt_id] = [size, count, stopped]
        return stored

    def _stored_event(self, attempt_id: int, event: AttemptEventIn) -> AttemptEvent:
        event = self._scrub_model(event)
        payload, truncated = cut_utf8(event.payload, EVENT_MAX_BYTES)
        return AttemptEvent(
            attempt_id=attempt_id, seq=0, kind=event.kind, tool=event.tool and event.tool[:NAME_MAX],
            file=event.file, tool_use_id=event.tool_use_id and event.tool_use_id[:NAME_MAX],
            payload=payload, truncated=truncated,
        )

    def _attempt_file(self, attempt_id: int, name: str) -> str | None:
        """The name under which the attempt's events have the file that a finding calls `name`."""
        row = self._one(
            "SELECT a.task_id, c.files, c.files_omitted FROM attempts a LEFT JOIN commits c ON c.attempt_id = a.id"
            " WHERE a.id=?", (attempt_id,))
        if row is None:
            return None
        changed = [f["path"] for f in json.loads(row["files"] or "[]")]
        return resolve_file(name, changed, row["task_id"], complete=not row["files_omitted"])

    def read_events(
        self, attempt_id: int, from_seq: int, limit: int, file: str | None = None,
        max_bytes: int = EVENT_PAGE_MAX_BYTES,
    ) -> list[AttemptEvent]:
        """Up to `limit` events and about `max_bytes` of JSON, but at least one event if there is any.

        `file` may be named the way a finding names it, see `resolve_file`.
        """
        sql, params = "SELECT * FROM attempt_events WHERE attempt_id=? AND seq>=?", [attempt_id, from_seq]
        if file is not None:
            sql += " AND file=?"
            params.append(self._attempt_file(attempt_id, file))
        events: list[AttemptEvent] = []
        size = 0
        with self._lock:
            cursor = self._conn.execute(sql + " ORDER BY seq LIMIT ?", (*params, limit))
            try:
                for r in cursor:  # one by one: 500 events may be over 100 MB
                    event = AttemptEvent.model_validate(dict(r))
                    size += wire_size(event)
                    if events and size > max_bytes:
                        break
                    events.append(event)
            finally:
                cursor.close()
        return events

    # ---- commits ----

    def _insert_commit(self, c: sqlite3.Connection, attempt_id: int, commit: CommitDetail) -> None:
        """`commit` is scrubbed already; whose commit it is comes from the attempt, not from the object."""
        task_id, agent = c.execute(
            "SELECT task_id, json_extract(agent_snapshot, '$.name') FROM attempts WHERE id=?", (attempt_id,)
        ).fetchone()
        files, omitted = _files_json(commit.files)
        diff, cut = cut_utf8(commit.diff, DIFF_MAX_BYTES)
        c.execute(
            "INSERT INTO commits(attempt_id, sha, parent, task_id, subject, agent_name, files, files_omitted, diff,"
            " diff_truncated, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (attempt_id, commit.sha, commit.parent, task_id, cut_marked(commit.subject, TITLE_MAX_BYTES),
             agent or "", files, commit.files_omitted + omitted, diff, int(cut or commit.diff_truncated),
             commit.created_at.isoformat()),
        )

    def _commit(self, model: type[M], r: sqlite3.Row, branch: set[str] | None = None) -> M:
        d = dict(r)
        d["files"] = json.loads(d["files"])
        d["replaced"] = d["sha"] not in (self._branch(d["task_id"]) if branch is None else branch)
        return model.model_validate(d)

    def _branch(self, task_id: int) -> set[str]:
        """The task's own commits that its head leads back to."""
        parents = dict(self._all("SELECT sha, parent FROM commits WHERE task_id=?", (task_id,)))
        sha = self._one("SELECT head_commit FROM tasks WHERE id=?", (task_id,))[0]
        found: set[str] = set()
        while sha in parents and sha not in found:
            found.add(sha)
            sha = parents[sha]
        return found

    def list_commits(self, task_id: int) -> list[CommitRecord]:
        """Oldest first, without diffs."""
        rows = self._all(f"SELECT {_COMMIT_COLUMNS} FROM commits WHERE task_id=? ORDER BY attempt_id", (task_id,))
        branch = self._branch(task_id) if rows else set()
        return [self._commit(CommitRecord, r, branch) for r in rows]

    def find_commits(self, prefix: str) -> list[CommitDetail]:
        """Commits whose SHA starts with the hex string `prefix`; two are enough to know it is ambiguous."""
        rows = self._all("SELECT * FROM commits WHERE sha>=? AND sha<? ORDER BY sha LIMIT 2", (prefix, prefix + "g"))
        return [self._commit(CommitDetail, r) for r in rows]

    # ---- queries ----

    def bounded_errors(self, task_id: int, open_only: bool = False) -> tuple[list[ErrorReport], int]:
        """A task's errors for one reply, most severe first, then newest; and how many were left out."""
        where = "f.task_id=?" + (" AND f.status='open'" if open_only else "")
        total = self._one(f"SELECT COUNT(*) FROM findings f WHERE {where}", (task_id,))[0]
        rank = " ".join(f"WHEN '{s.value}' THEN {i}" for i, s in enumerate(Severity))
        found = self._errors(where, (task_id, TASK_ERRORS_MAX), order=f"CASE f.severity {rank} END, f.id DESC LIMIT ?")
        errors = _fitting(found, TASK_ERRORS_MAX_BYTES)
        return errors, total - len(errors)

    def list_history(
        self, project_id: int | None = None, task_id: int | None = None, agent: str | None = None,
        kind: HistoryKind | None = None, security: bool | None = None, cursor: str | None = None, limit: int = 50,
    ) -> tuple[list[HistoryItem], str | None]:
        """Newest first, and the cursor of the next page. ValueError: `cursor` did not come from here."""
        where, params = ["1"], []
        for clause, value in (
            ("k.task_id IN (SELECT id FROM tasks WHERE project_id=?)", project_id), ("k.task_id=?", task_id),
            ("k.agent=?", agent), ("k.kind=?", kind and HistoryKind(kind).value),
            ("k.security=?", None if security is None else int(security)),
        ):
            if value is not None:
                where.append(clause)
                params.append(value)
        if cursor is not None:
            where.append("(k.ts, k.kind, k.id) < (?, ?, ?)")
            params += _decode_cursor(cursor)
        keys = (f"SELECT * FROM ({_HISTORY_KEYS}) k WHERE {' AND '.join(where)}"
                " ORDER BY k.ts DESC, k.kind DESC, k.id DESC LIMIT ?")
        rows = self._all(_HISTORY_SELECT.format(keys=keys), (*params, limit + 1))
        items = []
        for r in rows[:limit]:
            d = dict(r)
            row_id, sha = d.pop("id"), d.pop("sha")
            d["title"] = _one_line(d["title"], HISTORY_TITLE_MAX)
            d["task_title"] = _one_line(d["task_title"], HISTORY_TITLE_MAX)
            items.append(HistoryItem(ref=sha or str(row_id), **d))
        last = rows[limit - 1] if len(rows) > limit else None
        return items, _encode_cursor(last["ts"], last["kind"], last["id"]) if last else None

    def error_context(
        self, finding_id: int, max_events: int = CONTEXT_MAX_EVENTS, max_bytes: int = CONTEXT_MAX_BYTES
    ) -> ErrorContext | None:
        """A finding and what led to it. Only a proven or a checked commit is shown, never a guess."""
        found = self._errors("f.id=?", (finding_id,))
        if not found:
            return None
        error = found[0]
        found_by = self.attempt_detail(error.attempt_id)
        assert found_by is not None  # a foreign key
        ctx = ErrorContext(error=error, found_by=found_by)
        by = error.introduced_attempt_id
        if by is None or error.attribution not in (AttributionKind.blame, AttributionKind.checked_commit):
            return ctx
        ctx.introduced_by = self.attempt_detail(by)
        row = self._one("SELECT * FROM commits WHERE attempt_id=?", (by,))
        ctx.commit = self._commit(CommitDetail, row) if row else None
        ctx.events_recorded = self._one("SELECT 1 FROM attempt_events WHERE attempt_id=? LIMIT 1", (by,)) is not None
        ctx.events_incomplete = self._one(
            "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind='text' AND tool=? LIMIT 1", (by, SERVICE)
        ) is not None
        room = min(EVENT_PAGE_MAX_BYTES, max_bytes - wire_size(ctx))
        if error.file and room > 0:
            events = self.read_events(by, 0, max_events, file=error.origin_file or error.file, max_bytes=room)
            # read_events gives one event even if it is too large; here the rest comes from attempt.events
            ctx.file_events = events if sum(map(wire_size, events)) <= room else []
        return ctx
