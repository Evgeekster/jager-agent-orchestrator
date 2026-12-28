"""In-memory ServiceFacade with a consistent sample history, for tests and for the app without a service.

`python -m tests.fakes.fake_service <socket>` serves it and keeps the running attempt's log alive.
Nothing here runs agents: a resumed or retried task just waits in its new state.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.protocol import ApiError, EventPage, HistoryPage, LogPage, ServiceFacade, TaskDetail
from agent_orchestrator.api.server import ApiServer
from agent_orchestrator.engine.events import EventBus
from agent_orchestrator.history import SERVICE
from agent_orchestrator.models import (
    STAGE1_STEPS, STEP_ORDER, Agent, AgentSnapshot, Attempt, AttemptDetail, AttemptEvent, AttemptStatus, Attribution,
    AttributionKind, Check, CommitDetail, CommitFile, CommitRecord, ErrorContext, ErrorReport, EventKind, Finding,
    FindingStatus, HistoryItem, HistoryKind, LogLine, LogStream, Outcome, Project, Role, ServiceStatus, Severity, Step,
    Task, TaskState, retry_blocked, utcnow,
)
from agent_orchestrator.workspace.git import remote_url_problem

START = datetime(2026, 12, 28, 8, 0, tzinfo=UTC)  # fixed, so tests and screenshots are repeatable
BIG_DIFF_BYTES = 2 * 1024 * 1024
ROLE_FOR = {Step.DEV: Role.dev, Step.REVIEW: Role.reviewer, Step.SECURITY: Role.security}
BASE_SHA = hashlib.sha1(b"base").hexdigest()


def _diff(path: str, line: int, added: list[str]) -> str:
    body = "".join(f"+{ln}\n" for ln in added)
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -{line},0 +{line},{len(added)} @@ def handler(request):\n{body}")


def _big_diff() -> str:
    """A bit over 2 MB in UTF-8, with quotes, Cyrillic, markup and terminal escapes in it."""
    row = '    "ключ-{i}": {{"имя": "жёлтый <b>\\"{i}\\"</b>", "ansi": "\x1b[31m"}},\n'
    out = [_diff("data/fixtures.json", 1, ["{"])]
    size, i = 0, 0
    while size <= BIG_DIFF_BYTES:
        out.append("+" + row.format(i=i))
        size += len(out[-1].encode())
        i += 1
    return "".join(out)


class FakeService(ServiceFacade):
    def __init__(self, bus: EventBus | None = None) -> None:
        self.bus = bus or EventBus()
        self.projects: dict[int, Project] = {}
        self.checks: dict[int, list[Check]] = {}
        self.agents: dict[int, Agent] = {}
        self.tasks: dict[int, Task] = {}
        self.attempts: dict[int, Attempt] = {}
        self.prompts: dict[int, tuple[str, list[int]]] = {}  # attempt id -> prompt, input finding ids
        self.commits: dict[int, CommitDetail] = {}  # by attempt id
        self.events: dict[int, list[AttemptEvent]] = {}
        self.logs: dict[int, list[LogLine]] = {}
        self.findings: dict[int, Finding] = {}
        self.stopped = asyncio.Event()  # set by stop_service
        self.started_at = START
        self._clock = START
        self._seed()

    # ---- building the sample ----

    def _tick(self, minutes: float = 3) -> datetime:
        self._clock += timedelta(minutes=minutes)
        return self._clock

    def _new_task(self, project_id: int, title: str, state: TaskState, **kw) -> Task:
        now = self._tick(1)
        tid = len(self.tasks) + 1
        if state != TaskState.QUEUED:
            kw = {"branch": f"ao/task-{tid}", "base_commit": BASE_SHA, **kw}
        self.tasks[tid] = Task(
            id=tid, project_id=project_id, title=title, state=state, created_at=now, updated_at=now,
            description=f"{title}.\nПодробности задачи.", acceptance_criteria=["работает", "есть тест"], **kw,
        )
        return self.tasks[tid]

    def _run(
        self, task: Task, step: Step, outcome: Outcome | None = Outcome.ok, *, error: str | None = None,
        summary: str = "", inputs: tuple[int, ...] = (), change: tuple[str, int, list[str]] | None = None,
        diff: str | None = None, recorded: bool = True,
    ) -> int:
        """Add one attempt (outcome None: still running) with its prompt, log, events and commit."""
        aid, start = len(self.attempts) + 1, self._tick()
        role = ROLE_FOR.get(step)
        agent = next((a for a in self.agents.values()
                      if a.project_id == task.project_id and a.role == role and a.active), None)
        number = 1 + sum(1 for a in self.attempts.values() if a.task_id == task.id and a.step == step)
        head = task.head_commit or BASE_SHA
        sha = hashlib.sha1(f"{task.id}/{aid}".encode()).hexdigest() if change else None
        done = outcome is not None
        cost = 0.12 if agent and done else 0.0
        self.attempts[aid] = Attempt(
            id=aid, task_id=task.id, agent_id=agent.id if agent else None, step=step, number=number,
            status=AttemptStatus.finished if done else AttemptStatus.running, outcome=outcome, summary=summary,
            error=error, cost_usd=cost, started_at=start, finished_at=self._tick() if done else None,
            agent_snapshot=AgentSnapshot.from_agent(agent) if agent else None, base_sha=head, commit_sha=sha,
        )
        self.logs[aid], self.events[aid] = [], []
        for text in ("session started", f"{step.value}: работаю над «{task.title}»", *([error] if error else [])):
            self._log(aid, text)
        if agent and recorded:
            self.prompts[aid] = (f"# Task: {task.title}\n\n{task.description}\n\nШаг {step.value} #{number}",
                                 list(inputs))
            path = change[0] if change else "README.md"
            self._event(aid, EventKind.text, f"Смотрю {path} <script>alert(1)</script>")
            self._event(aid, EventKind.tool_use, json.dumps({"file_path": path}), "Read", path, "toolu_1")
            self._event(aid, EventKind.tool_result, "1\tdef handler(request):", "Read", path, "toolu_1")
            if change:
                payload = json.dumps({"file_path": path, "new_string": "\n".join(change[2])}, ensure_ascii=False)
                self._event(aid, EventKind.tool_use, payload, "Edit", path, "toolu_2")
                self._event(aid, EventKind.tool_result, "ok", "Edit", path, "toolu_2")
                self._event(aid, EventKind.tool_use, '{"command": "make test"}', "Bash", None, "toolu_3")
        if change and agent and sha:
            path, line, added = change
            files = [CommitFile(path=path, added=len(added), deleted=0), CommitFile(path="docs/schema.png")]
            self.commits[aid] = CommitDetail(
                sha=sha, parent=head, task_id=task.id, attempt_id=aid, agent_name=agent.name, files=files,
                subject=f"ao: задача #{task.id} {task.title} (попытка {number})", created_at=self._clock,
                diff=diff or _diff(path, line, added), diff_truncated=diff is not None,
            )
            task.head_commit = sha
        task.cost_usd = round(task.cost_usd + cost, 2)
        task.updated_at = self._clock
        return aid

    def _log(self, aid: int, text: str, stream: LogStream = LogStream.stdout, ts: datetime | None = None) -> LogLine:
        lines = self.logs[aid]
        line = LogLine(attempt_id=aid, seq=len(lines) + 1, ts=ts or self._clock, stream=stream, text=text)
        lines.append(line)
        return line

    def _event(self, aid: int, kind: EventKind, payload: str, tool: str | None = None, file: str | None = None,
               tool_use_id: str | None = None) -> None:
        events = self.events[aid]
        events.append(AttemptEvent(attempt_id=aid, seq=len(events) + 1, ts=self._clock, kind=kind, tool=tool,
                                   file=file, tool_use_id=tool_use_id, payload=payload))

    def _find(self, attempt_id: int, severity: Severity, title: str, kind: AttributionKind, by: int | None = None,
              status: FindingStatus = FindingStatus.open, **kw) -> int:
        """Add a finding of `attempt_id`; `by` is the DEV attempt it is tied to."""
        fid = len(self.findings) + 1
        attribution = Attribution(kind=kind)
        if by is not None:
            c = self.commits[by]
            attribution = Attribution(kind=kind, commit=c.sha, commit_subject=c.subject, attempt_id=by,
                                      snippet="vm = db.get(vm_id)" if kind == AttributionKind.blame else None)
        elif kind == AttributionKind.preexisting:
            attribution = Attribution(kind=kind, commit=BASE_SHA, commit_subject="initial", snippet="old line")
        self.findings[fid] = Finding(
            id=fid, task_id=self.attempts[attempt_id].task_id, attempt_id=attempt_id, severity=severity, title=title,
            scenario=kw.pop("scenario", f"Как воспроизвести: {title}"), status=status, attribution=attribution, **kw)
        return fid

    def _seed(self) -> None:
        for pid, name, steps, protected in (
            (1, "cloud-emulator", STAGE1_STEPS, ["Makefile", ".github/*"]),
            (2, "demo-shop", STEP_ORDER, []),
        ):
            self.projects[pid] = Project(
                id=pid, name=name, repo=f"owner/{name}", remote_url=f"https://github.com/owner/{name}.git",
                enabled_steps=list(steps), protected_paths=protected)
            self.checks[pid] = [Check(id=pid, project_id=pid, position=0, name="tests", command="make test")]
            roles = [("dev", Role.dev), ("reviewer", Role.reviewer)]
            if pid == 1:  # the second project has no security agent yet
                roles.append(("security", Role.security))
            for agent_name, role in roles:
                aid = len(self.agents) + 1
                tools = ["Read", "Grep", "Glob"] + ([] if role.read_only else ["Edit", "Write", "Bash"])
                self.agents[aid] = Agent(id=aid, project_id=pid, name=agent_name, role=role, allowed_tools=tools,
                                         model="claude-opus-4-5" if role.read_only else "claude-sonnet-4-5",
                                         prompt=f"Ты агент {agent_name}.")
        ok, fail, crash = Outcome.ok, Outcome.fail, Outcome.crash
        blame, vms = AttributionKind.blame, "api/vms.py"

        # 1: two DEV rounds with a commit each, the third one is running
        t = self._new_task(1, "Удаление VM", TaskState.DEV)
        dev1 = self._run(t, Step.DEV, change=(vms, 88, ["vm = db.get(vm_id)", "vm.delete()"]))
        self._run(t, Step.CHECKS)
        rev1 = self._run(t, Step.REVIEW, fail, summary="замечаний: 3")
        f1 = self._find(rev1, Severity.high, "Нет проверки, что VM существует", blame, dev1, FindingStatus.fixed,
                        file=vms, line=88)
        self._find(rev1, Severity.medium, "Устаревший комментарий", AttributionKind.preexisting, file="README.md", line=1)
        self._find(rev1, Severity.low, "Неясное имя", AttributionKind.unknown)
        dev2 = self._run(t, Step.DEV, inputs=(f1,), change=(vms, 88, ["if vm is None:", "    raise NotFound(vm_id)"]))
        self._run(t, Step.CHECKS)
        self._run(t, Step.REVIEW, summary="замечаний нет")
        sec = self._run(t, Step.SECURITY, fail, summary="замечаний: 1")
        f2 = self._find(sec, Severity.high, "Доступ к чужой VM", blame, dev2, file=vms, line=89, category="authz",
                        scenario="Пользователь A удаляет VM пользователя B, подставив её id")
        t.returns = 2
        self._run(t, Step.DEV, None, inputs=(f2,))
        self.two_round_task, self.two_round_attempts = t.id, (dev1, dev2)

        # 2: a failed check tied to the checked commit only
        t = self._new_task(1, "Health-проверка", TaskState.DEV, paused=True, returns=1)
        dev = self._run(t, Step.DEV, change=("api/health.py", 1, ["def health():", "    return 1/0"]))
        chk = self._run(t, Step.CHECKS, fail, summary="проверки не пройдены: 1")
        self._find(chk, Severity.high, "tests", AttributionKind.checked_commit, dev, detail="E   ZeroDivisionError",
                   scenario="команда `make test` завершилась с кодом 2")

        # 3: blocked by three crashes; the first attempt is from before history was recorded
        t = self._new_task(1, "Терминал", TaskState.BLOCKED, crashes=3, blocked_step=Step.REVIEW,
                           blocked_reason="сбой шага REVIEW 3 раза подряд")
        self._run(t, Step.DEV, change=("web/term.js", 10, ["connect()"]), recorded=False)
        self._run(t, Step.CHECKS)
        for _ in range(3):
            self._run(t, Step.REVIEW, crash, error="timed out after 1800s")

        # 4: a secret in a commit
        t = self._new_task(1, "Загрузка в S3", TaskState.BLOCKED, tainted=True, blocked_step=Step.DEV,
                           blocked_reason="секрет в коммите: отзовите его")
        dev = self._run(t, Step.DEV, change=("app/s3.py", 5, ['KEY = "***"']))
        self._run(t, Step.CHECKS)
        self._run(t, Step.REVIEW)
        sec = self._run(t, Step.SECURITY, fail, summary="замечаний: 1")
        self._find(sec, Severity.critical, "Ключ доступа в коде", blame, dev, file="app/s3.py", line=5,
                   category="secret")

        # ... and one caught by the scan before the commit: the attempt crashes, there is nothing to blame it on
        t = self._new_task(1, "Отправка писем", TaskState.DEV, crashes=1)
        dev = self._run(t, Step.DEV, crash, error="секрет в изменениях: app/mail.py:3 (ключ AWS)")
        self._find(dev, Severity.critical, "Секрет в изменениях", AttributionKind.unknown, file="app/mail.py", line=3,
                   category="secret", scenario="ключ AWS попал бы в историю ветки")

        # finished, with a pull request and a 2 MB diff
        t = self._new_task(1, "Тестовые данные", TaskState.HUMAN,
                           pr_url="https://github.com/owner/cloud-emulator/pull/7")
        dev = self._run(t, Step.DEV, change=("data/fixtures.json", 1, ["{"]), diff=_big_diff())
        self._run(t, Step.CHECKS)
        self._run(t, Step.REVIEW)
        sec = self._run(t, Step.SECURITY, summary="замечаний: 1")
        self._find(sec, Severity.low, "Лишние данные в примере", blame, dev, FindingStatus.reported,
                   file="data/fixtures.json", line=2, category="privacy")
        self._run(t, Step.PUBLISH, ok)

        # the remaining states
        for state, project_id in (
            (TaskState.QUEUED, 1), (TaskState.CHECKS, 1), (TaskState.REVIEW, 1), (TaskState.SECURITY, 1),
            (TaskState.PUBLISH, 1), (TaskState.TESTS, 2), (TaskState.QA, 2),
        ):
            t = self._new_task(project_id, f"Пример в состоянии {state.value}", state)
            if state not in (TaskState.QUEUED, TaskState.TESTS):
                self._run(t, Step.DEV, change=("app/main.py", 3, ["pass"]))

    # ---- driving it from tests ----

    def running_attempt(self) -> Attempt | None:
        return next((a for a in self.attempts.values() if a.status == AttemptStatus.running), None)

    async def emit_log(self, count: int = 1, interval_s: float = 0.0, text: str = "живая строка") -> None:
        """Append `count` lines to the running attempt's log and publish them as live events."""
        for _ in range(count):
            attempt = self.running_attempt()
            if attempt is None:
                return
            line = self._log(attempt.id, f"{text} {len(self.logs[attempt.id]) + 1}", ts=utcnow())
            self.bus.publish(p.LOG, line)
            await asyncio.sleep(interval_s)

    def add_crash(self, task_id: int, error: str) -> int:
        """A new crashed attempt, newer than everything else in the history."""
        aid = self._run(self.tasks[task_id], Step.REVIEW, Outcome.crash, error=error)
        self.bus.publish(p.ATTEMPT_CHANGED, self.attempts[aid])
        return aid

    def make_realistic(self) -> None:
        """Longer, lifelike texts for screenshots; opt-in, because tests rely on the plain seed."""
        for tid, title in (
            (1, "Удаление VM вместе с дисками и записями DNS"), (2, "Health-проверка для балансировщика"),
            (3, "Веб-терминал к виртуальной машине"), (4, "Загрузка образов в S3 с докачкой после обрыва"),
            (5, "Письма о готовности образа"), (6, "Тестовые данные для каталога образов"),
            (7, "Квоты на число VM для проекта"), (8, "Снимки дисков по расписанию"), (9, "Поиск VM по меткам"),
            (10, "Журнал действий пользователя"), (11, "Перенос VM между узлами"), (12, "Корзина: промокоды"),
            (13, "Возврат заказа из личного кабинета"),
        ):
            self.tasks[tid] = self.tasks[tid].model_copy(update={
                "title": title, "description": f"{title}.\n\nСейчас это делается вручную через консоль хоста. Нужен метод "
                "API и команда в клиенте; старое поведение не меняется.",
                "acceptance_criteria": ["Чужую VM удалить нельзя: ответ 404", "Повторный запрос возвращает 204",
                                        "Есть тесты на оба случая"]})
        running = self.running_attempt()
        for stream, text in (
            (LogStream.stdout, "Читаю замечание: доступ к чужой VM, api/vms.py:89"),
            (LogStream.stdout, "Read api/vms.py"), (LogStream.stdout, "Grep \"owner_id\" в api/, найдено 7 мест"),
            (LogStream.stdout, "В get_vm владелец проверяется, в delete_vm нет. Вынесу проверку в общую функцию."),
            (LogStream.stdout, "Edit api/vms.py"), (LogStream.stdout, "Edit tests/test_vms.py"),
            (LogStream.stdout, "Bash uv run pytest tests/test_vms.py -q"),
            (LogStream.stderr, "FAILED tests/test_vms.py::test_delete_foreign_vm - assert 403 == 404"),
            (LogStream.stdout, "Критерий требует 404: по коду ответа нельзя узнать, что VM существует. Исправляю."),
            (LogStream.stdout, "Edit api/errors.py"), (LogStream.stdout, "Bash uv run pytest tests/test_vms.py -q"),
            (LogStream.stdout, "14 passed in 1.82s"),
        ):
            self._log(running.id, text, stream, ts=utcnow())
        self.attempts[running.id] = running.model_copy(update={"started_at": utcnow() - timedelta(minutes=12)})

    # ---- lookups ----

    def _get(self, rows: dict, key: int, what: str):
        if key not in rows:
            raise ApiError(p.NOT_FOUND, f"{what} {key} not found")
        return rows[key]

    def _error(self, f: Finding) -> ErrorReport:
        task, found, a = self.tasks[f.task_id], self.attempts[f.attempt_id], f.attribution
        by = self.attempts[a.attempt_id] if a.attempt_id else None
        snap = by.agent_snapshot if by else None
        return ErrorReport(
            finding_id=f.id, severity=f.severity, title=f.title, scenario=f.scenario, detail=f.detail, file=f.file,
            line=f.line, category=f.category, snippet=a.snippet, attribution=a.kind, introduced_commit=a.commit,
            commit_subject=a.commit_subject, introduced_attempt_id=a.attempt_id,
            introduced_step=by.step if by else None, introduced_attempt_number=by.number if by else None,
            introduced_agent_name=snap.name if snap else None, introduced_agent_role=snap.role if snap else None,
            introduced_agent_model=snap.model if snap else None, attempt_id=found.id, attempt_step=found.step,
            attempt_number=found.number,
            attempt_agent_name=found.agent_snapshot.name if found.agent_snapshot else None,
            status=f.status, task_id=task.id, task_title=task.title,
        )

    def _changed(self, task: Task, **fields) -> Task:
        task = task.model_copy(update={**fields, "updated_at": utcnow()})
        self.tasks[task.id] = task
        self.bus.publish(p.TASK_CHANGED, task)
        return task

    # ---- ServiceFacade: projects, agents, tasks ----

    async def list_projects(self) -> list[Project]:
        return [x for x in self.projects.values() if not x.archived]

    async def save_project(self, project: Project, checks: list[Check]) -> Project:
        try:
            project = Project.model_validate(project.model_dump())
        except ValueError as e:
            raise ApiError(p.VALIDATION_ERROR, str(e)) from None
        if (problem := remote_url_problem(project.remote_url)) is not None:
            raise ApiError(p.VALIDATION_ERROR, problem)
        unsupported = [s.value for s in project.enabled_steps if s not in STAGE1_STEPS]
        if unsupported:
            raise ApiError(p.VALIDATION_ERROR, f"шаги пока не поддерживаются: {unsupported}")
        if project.id is not None:
            self._get(self.projects, project.id, "project")
        if any(x.name == project.name and x.id != project.id for x in self.projects.values()):
            raise ApiError(p.VALIDATION_ERROR, f"проект не сохранён: имя {project.name} занято")
        pid = project.id or max(self.projects, default=0) + 1
        self.projects[pid] = project.model_copy(update={"id": pid})
        self.checks[pid] = [c.model_copy(update={"id": i, "project_id": pid}) for i, c in enumerate(checks, 1)]
        return self.projects[pid]

    async def archive_project(self, project_id: int) -> None:
        project = self._get(self.projects, project_id, "project")
        self.projects[project_id] = project.model_copy(update={"archived": True})

    async def list_checks(self, project_id: int) -> list[Check]:
        self._get(self.projects, project_id, "project")
        return self.checks.get(project_id, [])

    async def list_agents(self, project_id: int) -> list[Agent]:
        self._get(self.projects, project_id, "project")
        return [a for a in self.agents.values() if a.project_id == project_id]

    async def save_agent(self, agent: Agent) -> Agent:
        self._get(self.projects, agent.project_id, "project")
        aid = agent.id or max(self.agents, default=0) + 1
        if agent.active:
            for a in list(self.agents.values()):
                if (a.project_id, a.role) == (agent.project_id, agent.role):
                    self.agents[a.id] = a.model_copy(update={"active": False})
        self.agents[aid] = agent.model_copy(update={"id": aid})
        return self.agents[aid]

    async def list_tasks(self, project_id: int | None = None, state: TaskState | None = None) -> list[Task]:
        rows = [t for t in self.tasks.values()
                if project_id in (None, t.project_id) and state in (None, t.state)]
        return sorted(rows, key=lambda t: (t.state not in (TaskState.BLOCKED, TaskState.HUMAN), t.id))

    async def get_task(self, task_id: int) -> TaskDetail:
        task = self._get(self.tasks, task_id, "task")
        errors = [e for e in await self.task_errors(task_id) if e.status == FindingStatus.open]
        return TaskDetail(task=task, attempts=[a for a in self.attempts.values() if a.task_id == task_id],
                          open_findings=errors)

    async def add_task(
        self, project_id: int, title: str, description: str, acceptance_criteria: list[str]
    ) -> Task:
        project = self._get(self.projects, project_id, "project")
        if project.archived:
            raise ApiError(p.INVALID_STATE, f"project {project.name} is archived")
        criteria = [c.strip() for c in acceptance_criteria if c.strip()]
        if not criteria:
            raise ApiError(p.VALIDATION_ERROR, "нужен хотя бы один критерий приёмки")
        if not title.strip():
            raise ApiError(p.VALIDATION_ERROR, "нужен заголовок задачи")
        return self._changed(Task(id=max(self.tasks, default=0) + 1, project_id=project_id, title=title.strip(),
                                  description=description, acceptance_criteria=criteria))

    async def stop_task(self, task_id: int) -> Task:
        task = self._get(self.tasks, task_id, "task")
        if task.state in (TaskState.HUMAN, TaskState.BLOCKED):
            raise ApiError(p.INVALID_STATE, f"cannot stop a task in {task.state}")
        running = self.running_attempt()
        if running is not None and running.task_id == task_id:
            update = {"status": AttemptStatus.interrupted, "finished_at": utcnow()}
            self.attempts[running.id] = running.model_copy(update=update)
            self.bus.publish(p.ATTEMPT_CHANGED, self.attempts[running.id])
        return self._changed(task, paused=True)

    async def resume_task(self, task_id: int) -> Task:
        task = self._get(self.tasks, task_id, "task")
        if not task.paused:
            raise ApiError(p.INVALID_STATE, f"task {task_id} is not paused")
        return self._changed(task, paused=False)

    async def retry_task(self, task_id: int) -> Task:
        task = self._get(self.tasks, task_id, "task")
        if task.state != TaskState.BLOCKED:
            raise ApiError(p.INVALID_STATE, f"task {task_id} is {task.state}, not BLOCKED")
        t = retry_blocked(task)
        clean = {"head_commit": None, "tainted": False} if task.tainted else {}
        return self._changed(task, state=t.new_state, returns=0, crashes=0, blocked_reason=None, blocked_step=None,
                             paused=False, **clean)

    async def task_errors(self, task_id: int) -> list[ErrorReport]:
        self._get(self.tasks, task_id, "task")
        found = [self._error(f) for f in reversed(self.findings.values()) if f.task_id == task_id]
        return sorted(found, key=lambda e: list(Severity).index(e.severity))  # stable: newest first within one severity

    async def read_log(self, attempt_id: int, from_seq: int, limit: int) -> LogPage:
        attempt = self._get(self.attempts, attempt_id, "attempt")
        lines = self.logs[attempt_id][max(from_seq - 1, 0):][:limit]
        return LogPage(lines=lines, next_seq=lines[-1].seq + 1 if lines else from_seq, attempt_status=attempt.status)

    # ---- ServiceFacade: history ----

    async def get_attempt(self, attempt_id: int) -> AttemptDetail:
        attempt = self._get(self.attempts, attempt_id, "attempt")
        prompt, inputs = self.prompts.get(attempt_id, (None, []))
        return AttemptDetail(**dict(attempt), prompt=prompt, input_findings=[self._error(self.findings[i]) for i in inputs])

    async def read_events(self, attempt_id: int, from_seq: int, limit: int, file: str | None = None) -> EventPage:
        self._get(self.attempts, attempt_id, "attempt")
        events = [e for e in self.events[attempt_id] if e.seq >= from_seq and file in (None, e.file)][:limit]
        return EventPage(events=events, next_seq=events[-1].seq + 1 if events else from_seq)

    async def list_commits(self, task_id: int) -> list[CommitRecord]:
        self._get(self.tasks, task_id, "task")
        return [CommitRecord(**c.model_dump(include=set(CommitRecord.model_fields)))
                for c in self.commits.values() if c.task_id == task_id]

    async def get_commit(self, sha: str) -> CommitDetail:
        if not re.fullmatch(r"[0-9a-f]{7,64}", sha):
            raise ApiError(p.VALIDATION_ERROR, "нужно не меньше 7 знаков SHA")
        found = [c for c in self.commits.values() if c.sha.startswith(sha)]
        if not found:
            raise ApiError(p.NOT_FOUND, f"commit {sha} not found")
        if len(found) > 1:
            raise ApiError(p.VALIDATION_ERROR, f"SHA {sha} неоднозначен")
        return found[0]

    def _history(self) -> list[HistoryItem]:
        def item(attempt: Attempt, **kw) -> HistoryItem:
            task = self.tasks[attempt.task_id]
            return HistoryItem(project_id=task.project_id, task_id=task.id, task_title=task.title,
                               attempt_id=attempt.id, step=attempt.step, **kw)

        items = [item(self.attempts[c.attempt_id], kind=HistoryKind.commit, ref=c.sha, ts=c.created_at,
                      agent_name=c.agent_name, title=c.subject) for c in self.commits.values()]
        for f in self.findings.values():
            found, e = self.attempts[f.attempt_id], self._error(f)
            items.append(item(
                found, kind=HistoryKind.finding, ref=str(f.id), ts=found.finished_at, severity=f.severity,
                title=f.title, file=f.file, line=f.line, attribution=e.attribution,
                security=found.step == Step.SECURITY or f.category is not None,
                agent_name=e.introduced_agent_name if e.attribution == AttributionKind.blame else None))
        for a in self.attempts.values():
            if a.outcome == Outcome.crash:
                items.append(item(a, kind=HistoryKind.crash, ref=str(a.id), ts=a.finished_at,
                                  title=a.error or a.summary or "",
                                  agent_name=a.agent_snapshot.name if a.agent_snapshot else None))
        return items

    async def list_history(
        self, project_id: int | None = None, task_id: int | None = None, agent: str | None = None,
        kind: HistoryKind | None = None, security: bool | None = None, cursor: str | None = None, limit: int = 50,
    ) -> HistoryPage:
        def key(i: HistoryItem) -> tuple[str, str, str]:
            return i.ts.isoformat(), i.kind.value, i.ref

        items = [i for i in self._history()
                 if project_id in (None, i.project_id) and task_id in (None, i.task_id)
                 and agent in (None, i.agent_name) and kind in (None, i.kind) and security in (None, i.security)]
        items.sort(key=key, reverse=True)
        if cursor is not None:
            after = tuple(cursor.split("|"))
            if len(after) != 3:
                raise ApiError(p.VALIDATION_ERROR, "неверный cursor")
            items = [i for i in items if key(i) < after]
        page = items[:limit]
        return HistoryPage(items=page, next_cursor="|".join(key(page[-1])) if len(items) > limit else None)

    async def error_context(self, finding_id: int) -> ErrorContext:
        f = self._get(self.findings, finding_id, "finding")
        by = f.attribution.attempt_id
        events = self.events[by] if by is not None else []
        return ErrorContext(
            error=self._error(f), found_by=await self.get_attempt(f.attempt_id),
            commit=self.commits[by] if by is not None else None,
            introduced_by=await self.get_attempt(by) if by is not None else None,
            file_events=[e for e in events if f.file and e.file == f.file][:p.ERROR_CONTEXT_MAX_EVENTS],
            events_recorded=bool(events),
            events_incomplete=any(e.kind == EventKind.text and e.tool == SERVICE for e in events),
        )

    # ---- ServiceFacade: service ----

    async def service_status(self) -> ServiceStatus:
        running = self.running_attempt()
        return ServiceStatus(
            pid=4242, version="0.1.0", protocol=p.PROTOCOL_VERSION, started_at=self.started_at,
            running_task_id=running.task_id if running else None, running_attempt_id=running.id if running else None,
            problems=["slirp4netns не найден"], missing_tokens=["AO_TELEGRAM_TOKEN"],
            env_path="/home/user/.config/agent-orchestrator/env",
        )

    async def stop_service(self, force: bool) -> None:
        if self.running_attempt() is not None and not force:
            raise ApiError(p.INVALID_STATE, "идёт шаг; остановка прервёт его")
        self.stopped.set()


async def serve(socket: Path, interval_s: float) -> None:
    fake = FakeService()
    server = ApiServer(socket, fake, fake.bus)
    await server.start()

    async def live() -> None:
        while True:
            await fake.emit_log()
            await asyncio.sleep(interval_s)

    log = asyncio.create_task(live())
    try:
        await fake.stopped.wait()
        await asyncio.sleep(0.2)  # let the reply to service.stop out
    finally:
        log.cancel()
        await server.stop()


def main() -> None:
    parser = argparse.ArgumentParser(prog="fake_service")
    parser.add_argument("socket", type=Path)
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between live log lines")
    args = parser.parse_args()
    try:
        asyncio.run(serve(args.socket, args.interval))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
