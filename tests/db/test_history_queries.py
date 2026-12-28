"""history.list and error.context on a real database; no clone is ever involved."""
import base64
import json

import pytest

from agent_orchestrator.models import (
    AttemptEventIn, Attribution, AttributionKind, CommitDetail, CommitFile, EventKind, FindingIn, FindingStatus, HistoryKind, Outcome, Role,
    Severity, Step, StepResult, Task, TaskState, Transition,
)

from .conftest import make_agent

FILE = "api/vms.py"


class World:
    """Builds attempts the way the engine does."""

    def __init__(self, db, project):
        self.db, self.project = db, project
        self.agents = {r: db.save_agent(make_agent(project.id, n, r)) for n, r in (
            ("dev-1", Role.dev), ("rev-1", Role.reviewer), ("sec-1", Role.security))}
        self.task = self.new_task("Сделать X")

    def new_task(self, title, project=None):
        return self.db.add_task(Task(project_id=(project or self.project).id, title=title, description="d",
                                     acceptance_criteria=["a"]))

    def finish(self, attempt, outcome=Outcome.ok, **result):
        self.db.finish_step(attempt.id, StepResult(outcome=outcome, **result),
                            Transition(new_state=TaskState.DEV, returns=0, crashes=0), {})
        return attempt.id

    def dev(self, task=None, inputs=(), text="", commit=True):
        a = self.db.start_attempt((task or self.task).id, Step.DEV, self.agents[Role.dev])
        self.db.record_prompt(a.id, f"prompt {a.id}", list(inputs))
        for file in (FILE, "other.py", None):
            self.db.append_event(a.id, AttemptEventIn(kind=EventKind.tool_use, tool="Edit", file=file, payload=text))
        c = CommitDetail(sha=f"{a.id:040x}", parent="0" * 40, task_id=0, attempt_id=0, subject=f"round {a.number}",
                         agent_name="dev-1", diff=f"diff of {a.id}", files=[CommitFile(path=FILE, added=1, deleted=0)]) if commit else None
        return self.finish(a, commit=c)

    def find(self, *findings, step=Step.REVIEW, outcome=Outcome.fail, task=None, **kw):
        role = {Step.REVIEW: Role.reviewer, Step.SECURITY: Role.security}.get(step)
        a = self.db.start_attempt((task or self.task).id, step, self.agents.get(role))
        self.finish(a, outcome, findings=list(findings), **kw)
        return [e.finding_id for e in reversed(self.db.task_errors((task or self.task).id)) if e.attempt_id == a.id]


def finding(title="f", kind=AttributionKind.unknown, by=None, file=FILE, **kw):
    commit = f"{by:040x}" if by else ("9" * 40 if kind == AttributionKind.preexisting else None)
    return FindingIn(severity=Severity.high, title=title, scenario="s", file=file, line=3,
                     attribution=Attribution(kind=kind, commit=commit, attempt_id=by), **kw)


@pytest.fixture
def w(db, project):
    return World(db, project)


def titles(items):
    return [i.title for i in items]


# ---- history.list ----

def test_items_of_every_kind_newest_first(w):
    dev = w.dev()
    (fid,) = w.find(finding("bug", AttributionKind.blame, dev))
    w.find(step=Step.CHECKS, outcome=Outcome.crash, error="упало\n" + "x" * 5000)
    crash, bug, commit = w.db.list_history()[0]
    assert [i.kind for i in (crash, bug, commit)] == [HistoryKind.crash, HistoryKind.finding, HistoryKind.commit]
    assert (commit.ref, commit.title, commit.agent_name, commit.step) == (f"{dev:040x}", "round 1", "dev-1", Step.DEV)
    assert (bug.ref, bug.severity, bug.file, bug.line, bug.agent_name, bug.attribution, bug.step) == (
        str(fid), Severity.high, FILE, 3, "dev-1", AttributionKind.blame, Step.REVIEW)
    assert crash.ref == str(crash.attempt_id) and crash.agent_name is None and crash.title.startswith("упало x")
    assert len(crash.title) <= 501 and "\n" not in crash.title
    assert {(i.project_id, i.task_id, i.task_title) for i in (crash, bug, commit)} == {
        (w.project.id, w.task.id, "Сделать X")}


def test_crash_recorded_before_schema_3_keeps_its_text(w):
    w.find(step=Step.CHECKS, outcome=Outcome.crash, summary="старый сбой")
    assert titles(w.db.list_history()[0]) == ["старый сбой"]


def test_paging_with_equal_timestamps_while_rows_arrive(w):
    for n in range(4):
        w.find(*(finding(f"{n}-{i}") for i in range(3)), outcome=Outcome.crash, error=f"crash {n}")
        w.dev()
    w.db._conn.execute("UPDATE attempts SET finished_at='2026-01-01T00:00:00+00:00'")
    full, end = w.db.list_history(limit=200)
    assert len(full) == 20 and end is None
    paged, cursor = [], None
    while True:
        items, cursor = w.db.list_history(cursor=cursor, limit=3)
        paged += items
        w.find(finding("newer"))
        if cursor is None:
            break
    assert paged == full


def test_an_exact_last_page_has_no_cursor(w):
    w.find(finding("a"), finding("b"))
    assert w.db.list_history(limit=2)[1] is None and w.db.list_history(limit=1)[1] is not None


def cursor_of(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()


@pytest.mark.parametrize("cursor", [
    "", "garbage", "жук", "\ud800", cursor_of(5), cursor_of(["x", "crash", 1]), cursor_of(["2026-01-01T00:00:00+00:00", "crash"]),
    cursor_of(["2026-01-01T00:00:00+00:00", "nope", 1]), cursor_of(["2026-01-01T00:00:00+00:00", "crash", 2**70]),
    cursor_of(["2026-01-01T00:00:00+00:00", "crash", "1"]), cursor_of([None, "crash", 1]), cursor_of([[], {}, 1]),
], ids=repr)
def test_bad_cursor_is_a_value_error(w, cursor):
    with pytest.raises(ValueError):
        w.db.list_history(cursor=cursor)


def test_filters(w, db):
    from agent_orchestrator.models import Project
    dev = w.dev()
    w.find(finding("blamed", AttributionKind.blame, dev), finding("checked", AttributionKind.checked_commit, dev),
           finding("old", AttributionKind.preexisting), finding("unknown"))
    w.find(finding("sec", AttributionKind.blame, dev), step=Step.SECURITY)
    w.find(finding("leak", category="secret"), step=Step.DEV, outcome=Outcome.crash, error="секрет")
    second = db.save_project(Project(name="second", repo="r", remote_url="u"))
    other = w.new_task("другая", second)
    w.find(finding("foreign"), task=other)

    def got(**kw):
        return set(titles(db.list_history(limit=200, **kw)[0]))

    assert got(project_id=second.id) == got(task_id=other.id) == {"foreign"}
    assert got(agent="dev-1") == {"blamed", "sec", "round 1"}  # nobody is blamed without proof
    assert got(kind=HistoryKind.commit) == {"round 1"} and got(kind=HistoryKind.crash) == {"секрет"}
    assert got(security=True) == {"sec", "leak"}
    assert got(security=False) == got() - {"sec", "leak"}
    assert got(security=True, agent="dev-1", kind=HistoryKind.finding, project_id=w.project.id) == {"sec"}
    assert got(security=True, kind=HistoryKind.commit) == set()
    assert {i.agent_name for i in db.list_history(limit=200)[0] if i.title in ("checked", "old", "unknown")} == {None}


def test_checked_commit_is_not_an_error_of_the_agent(w):
    dev = w.dev()
    w.find(finding("checked", AttributionKind.checked_commit, dev), finding("blamed", AttributionKind.blame, dev))
    assert titles(w.db.errors_by_agent(w.project.id, "dev-1")) == ["blamed"]


def test_commits_that_left_the_branch_stay_in_history(w):
    old = w.dev()
    w.db.update_task(w.task.id, state=TaskState.BLOCKED, tainted=True, head_commit=f"{old:040x}")
    w.db.update_task(w.task.id, state=TaskState.DEV, tainted=False, head_commit=None)
    w.dev()
    assert titles(w.db.list_history(kind=HistoryKind.commit)[0]) == ["round 2", "round 1"]


# ---- error.context ----

def test_error_from_round_two_leads_to_round_two(w):
    first = w.dev(text="one")
    (old,) = w.find(finding("first bug", AttributionKind.blame, first))
    second = w.dev(inputs=[old], text="two")
    (fid,) = w.find(finding("second bug", AttributionKind.blame, second))
    ctx = w.db.error_context(fid)
    assert ctx.error.title == "second bug" and ctx.found_by.agent_snapshot.name == "rev-1"
    assert (ctx.commit.sha, ctx.commit.diff, ctx.commit.subject) == (f"{second:040x}", f"diff of {second}", "round 2")
    assert (ctx.introduced_by.number, ctx.introduced_by.prompt) == (2, f"prompt {second}")
    assert titles(ctx.introduced_by.input_findings) == ["first bug"]
    assert [(e.attempt_id, e.file, e.payload) for e in ctx.file_events] == [(second, FILE, "two")]
    assert ctx.events_recorded and w.db.error_context(999) is None


def test_checked_commit_has_the_commit_but_stays_unproven(w):
    dev = w.dev()
    ctx = w.db.error_context(w.find(finding(kind=AttributionKind.checked_commit, by=dev, file=None))[0])
    assert ctx.commit.attempt_id == ctx.introduced_by.id == dev and ctx.events_recorded and ctx.file_events == []
    assert ctx.error.attribution == AttributionKind.checked_commit


@pytest.mark.parametrize("kind", [AttributionKind.preexisting, AttributionKind.unknown])
def test_no_culprit_is_named_without_attribution(w, kind):
    dev = w.dev()
    ctx = w.db.error_context(w.find(finding(kind=kind, by=dev))[0])  # even if the row points at an attempt
    assert ctx.commit is None and ctx.introduced_by is None and ctx.file_events == [] and not ctx.events_recorded


def test_context_of_an_attempt_older_than_schema_3(w, db):
    a = db.start_attempt(w.task.id, Step.DEV, w.agents[Role.dev])
    w.finish(a)
    ctx = db.error_context(w.find(finding(kind=AttributionKind.blame, by=a.id))[0])
    assert ctx.introduced_by.id == a.id and ctx.introduced_by.prompt is None
    assert ctx.commit is None and not ctx.events_recorded
    orphan = db.error_context(w.find(finding(kind=AttributionKind.checked_commit))[0])  # no attempt id at all
    assert orphan.commit is None and orphan.introduced_by is None


def test_file_named_differently_by_the_reviewer_still_matches(w):
    dev = w.dev()
    ctx = w.db.error_context(w.find(finding(kind=AttributionKind.blame, by=dev, file="./api//vms.py"))[0])
    assert [e.file for e in ctx.file_events] == [FILE]


def test_absolute_path_of_the_clone_is_matched_with_the_commit(w, db):
    dev = w.dev()
    ctx = db.error_context(w.find(finding(kind=AttributionKind.blame, by=dev, file=f"/home/u/clones/1/{FILE}"))[0])
    assert [e.file for e in ctx.file_events] == [FILE]
    assert [e.file for e in db.read_events(dev, 0, 10, file=f"/home/u/clones/1/{FILE}")] == [FILE]  # and so does paging


def attempt_with(w, files, events, omitted=0):
    a = w.db.start_attempt(w.task.id, Step.DEV, w.agents[Role.dev])
    w.db.append_events(a.id, [AttemptEventIn(kind=EventKind.tool_use, tool="Edit", file=f, payload=str(f)) for f in events])
    w.finish(a, commit=None if files is None else CommitDetail(
        sha=f"{a.id:040x}", parent="0" * 40, task_id=0, attempt_id=0, subject="s", agent_name="x", diff="d",
        files=[CommitFile(path=f) for f in files], files_omitted=omitted))
    return a.id


@pytest.mark.parametrize("files,events,omitted,path,want", [
    (["package.json", "web/package.json"], ["package.json", "web/package.json"], 0, "/clones/1/web/package.json",
     ["web/package.json"]),
    (["package.json", "web/package.json"], ["package.json"], 0, "/clones/1/web/package.json", []),  # web/ through Bash
    (["vms.py"], ["vms.py", "zapi/vms.py"], 1, "/clone/zapi/vms.py", []),  # the real file fell off the list
    (["vms.py"], ["vms.py", "zapi/vms.py"], 1, "zapi/vms.py", ["zapi/vms.py"]),
    (["vms.py"], ["vms.py", "zapi/vms.py"], 1, "/x/demo/task-{task}/zapi/vms.py", ["zapi/vms.py"]),
    (None, ["vms.py"], 0, "/clone/zapi/vms.py", []),  # no commit recorded: nothing to match with
    (None, ["vms.py", "zapi/vms.py"], 0, "/x/demo/task-{task}/zapi/vms.py", ["zapi/vms.py"]),
])
def test_never_the_actions_of_another_file(w, db, files, events, omitted, path, want):
    by = attempt_with(w, files, events, omitted)
    path = path.format(task=w.task.id)
    ctx = db.error_context(w.find(finding(kind=AttributionKind.blame, by=by, file=path))[0])
    assert [e.payload for e in ctx.file_events] == want == [e.payload for e in db.read_events(by, 0, 9, file=path)]


def test_context_says_when_the_recording_is_incomplete(w, db):
    from agent_orchestrator.history import SERVICE, service_note

    def incomplete(*events):
        a = db.start_attempt(w.task.id, Step.DEV, w.agents[Role.dev])
        db.append_events(a.id, events)
        w.finish(a)
        return db.error_context(w.find(finding(kind=AttributionKind.blame, by=a.id))[0]).events_incomplete

    assert not incomplete(AttemptEventIn(kind=EventKind.tool_use, tool=SERVICE, payload="x"))
    assert incomplete(service_note("строка не разобрана"))
    db._event_cap_bytes = 250
    assert incomplete(*[AttemptEventIn(kind=EventKind.text, payload="x")] * 5)


# ---- a task's errors ----

def test_task_errors_are_bounded_most_severe_first(w, db, monkeypatch):
    from agent_orchestrator.db import history as h
    monkeypatch.setattr(h, "TASK_ERRORS_MAX", 3)
    order = [Severity.low, Severity.critical, Severity.medium, Severity.high, Severity.critical]
    w.find(*(finding(str(i)).model_copy(update={"severity": s}) for i, s in enumerate(order)))
    errors, omitted = db.bounded_errors(w.task.id)
    assert titles(errors) == ["4", "1", "3"] and omitted == 2
    db.set_findings_status([errors[0].finding_id], FindingStatus.fixed)
    errors, omitted = db.bounded_errors(w.task.id, open_only=True)
    assert titles(errors) == ["1", "3", "2"] and omitted == 1
    monkeypatch.setattr(h, "TASK_ERRORS_MAX", 100)
    assert titles(db.bounded_errors(w.task.id)[0]) == ["4", "1", "3", "2", "0"] and db.bounded_errors(999) == ([], 0)


def test_a_renamed_file_is_not_guessed(w, db):
    dev = w.dev()
    ctx = db.error_context(w.find(finding(kind=AttributionKind.blame, by=dev, file="renamed.py"))[0])
    assert ctx.file_events == [] and ctx.events_recorded


def test_context_events_are_capped_by_count_and_by_size(w, db):
    a = db.start_attempt(w.task.id, Step.DEV, w.agents[Role.dev])
    for _ in range(12):
        db.append_event(a.id, AttemptEventIn(kind=EventKind.text, file=FILE, payload="\x1b" * 1000))
    w.finish(a)
    (fid,) = w.find(finding(kind=AttributionKind.blame, by=a.id))
    assert len(db.error_context(fid, max_events=5).file_events) == 5
    small = db.error_context(fid, max_bytes=20_000)
    assert 0 < len(small.file_events) < 4 and len(small.model_dump_json()) < 20_000
    none = db.error_context(fid, max_bytes=10)  # the rest of the reply already uses up the space
    assert none.file_events == [] and none.events_recorded


def test_the_old_name_of_a_renamed_file_is_kept_and_used(w, db):
    dev = w.dev()
    f = finding(kind=AttributionKind.blame, by=dev, file="renamed.py")
    f.attribution.origin_file = FILE
    (fid,) = w.find(f)
    ctx = db.error_context(fid)
    assert (ctx.error.file, ctx.error.origin_file) == ("renamed.py", FILE)
    assert ctx.file_events and {e.file for e in ctx.file_events} == {FILE}
    assert db.list_findings(w.task.id)[0].attribution.origin_file == FILE
    f.attribution.origin_file = "п" * 10_000
    (fid,) = w.find(f)
    assert len(db.error_context(fid).error.origin_file.encode()) < 5000
