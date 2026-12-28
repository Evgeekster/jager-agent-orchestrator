"""The running service: wires db, engine, executors, API and notifications; implements ServiceFacade."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

import httpx

from agent_orchestrator.api.protocol import (
    ERROR_CONTEXT_MAX_EVENTS,
    HISTORY_DEFAULT_LIMIT,
    MAX_REPLY_BYTES,
    PROTOCOL_VERSION,
    TASK_CHANGED,
    ApiError,
    ErrorList,
    EventPage,
    HistoryPage,
    LogPage,
    TaskDetail,
)
from agent_orchestrator.api.server import ApiServer
from agent_orchestrator.db import Database
from agent_orchestrator.engine import Engine, EventBus
from agent_orchestrator.models import (
    STAGE1_STEPS,
    Agent,
    AttemptDetail,
    Check,
    CommitDetail,
    CommitRecord,
    Config,
    ErrorContext,
    ErrorReport,
    HistoryKind,
    OutboxMessage,
    Project,
    ServiceStatus,
    Step,
    Task,
    TaskState,
    utcnow,
)
from agent_orchestrator.notify.outbox import OutboxDispatcher
from agent_orchestrator.notify.telegram import TelegramNotifier
from agent_orchestrator.notify.base import Notifier
from agent_orchestrator.paths import Paths
from agent_orchestrator.publish import GitHubHost
from agent_orchestrator.runner.base import AgentRunner
from agent_orchestrator.runner.claude import ClaudeCodeRunner, find_claude
from agent_orchestrator.sandbox.base import Sandbox, SandboxError
from agent_orchestrator.sandbox.bwrap import resolve_ro_paths
from agent_orchestrator.sandbox.runner import BwrapSandbox, missing_programs
from agent_orchestrator.security.redact import Redactor
from agent_orchestrator.workspace.git import GitError, remote_url_problem
from agent_orchestrator.workspace.githost import GitHost
from agent_orchestrator.workspace.workspace import Workspace

from .env_file import TOKENS
from .executors import NO_GITHUB_TOKEN, ChecksExecutor, DevExecutor, PublishExecutor, ReviewExecutor, SecurityExecutor
from .fake_githost import FileGitHost

log = logging.getLogger(__name__)

OUTBOX_INTERVAL_S = 5.0
PURGE_INTERVAL_S = 24 * 3600.0
SOCKET_CHECK_S = 1.0
STOP_DELAY_S = 0.2  # lets the reply to service.stop reach the client

_NOT_STORED = (sqlite3.IntegrityError, OverflowError)  # the second: a number that does not fit


def _not_stored(what: str, error: Exception) -> ApiError:
    """The text of SQLite is for the log: it names tables, not what to do."""
    log.warning("%s was not saved: %s", what, error)
    hint = "слишком большое число" if isinstance(error, OverflowError) else "значения противоречат уже сохранённым"
    return ApiError("validation_error", f"{what} не сохранён: {hint}")


GitHostFactory = Callable[[], GitHost | None]
NotifierFactory = Callable[[Project], Notifier | None]


class Service:
    def __init__(
        self,
        config: Config,
        *,
        sandbox: Sandbox | None = None,
        env_file: Path | None = None,
        runner: AgentRunner | None = None,
        githost_factory: GitHostFactory | None = None,
        notifier_factory: NotifierFactory | None = None,
    ) -> None:
        self.config = config
        self.redactor = Redactor(config.tokens())  # before the database: its store redacts as well
        self.db = Database(config.db_path, log_cap_bytes=config.log_cap_bytes, redact=self.redactor.redact)
        self.bus = EventBus(queue_size=config.client_queue_max)
        self.private_dirs = [config.db_path.parent, config.clone_root, config.mirror_root, config.socket_path.parent]
        self.sandbox = sandbox or BwrapSandbox(self.private_dirs)
        self.workspace = Workspace(config, self.sandbox, self.redactor)
        self.runner = runner or ClaudeCodeRunner(config, self.sandbox, self.redactor)
        self.env_file = env_file or Paths.from_env().env_file
        self.started_at = utcnow()
        self._stop: asyncio.Event | None = None
        self._socket_lost = False
        self.outbox_interval_s = OUTBOX_INTERVAL_S
        self._http: httpx.AsyncClient | None = None
        self._githost_factory = githost_factory or self._default_githost
        self._notifier_factory = notifier_factory or self._default_notifier
        self.executors = {
            Step.DEV: DevExecutor(self.db, self.workspace, self.runner, self._cannot_publish),
            Step.CHECKS: ChecksExecutor(self.db, self.workspace),
            Step.REVIEW: ReviewExecutor(self.db, self.workspace, self.runner, self._cannot_publish),
            Step.SECURITY: SecurityExecutor(self.db, self.workspace, self.runner, self._cannot_publish),
            Step.PUBLISH: PublishExecutor(self.db, self.workspace, self._githost_factory, self._cannot_publish),
        }
        self.engine = Engine(
            self.db, self.executors, self.bus,
            poll_interval=config.poll_interval_s, on_recover=self._on_recover,
            redactor=self.redactor,
        )
        self.api = ApiServer(config.socket_path, self, self.bus)
        self.outbox = OutboxDispatcher(self.db, self._notifier_for)

    # ---- collaborators ----

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=30.0)
        return self._http

    def _default_githost(self) -> GitHost | None:
        if self.config.githost == "fake-file":  # test-only option, see Config.githost
            if self.config.fake_githost_path is None:
                raise ValueError('githost = "fake-file" requires fake_githost_path')
            return FileGitHost(self.config.fake_githost_path)
        token = self.config.github_token()
        return GitHubHost(token, self._client(), self.redactor.redact) if token else None

    def _cannot_publish(self, project: Project) -> str | None:
        if (problem := remote_url_problem(project.remote_url)) is not None:  # saved by an older version
            return f"{problem}. Исправьте проект и повторите задачу"
        if self._githost_factory() is None:
            return (f"{NO_GITHUB_TOKEN}: впишите AO_GITHUB_TOKEN в {self.env_file}, выполните ao service stop "
                    "и повторите задачу")
        return None

    def _default_notifier(self, project: Project) -> Notifier | None:
        token = self.config.telegram_token()
        if not token or not project.notify_channel:
            return None
        return TelegramNotifier(token, project.notify_channel, self._client())

    def _notifier_for(self, msg: OutboxMessage) -> Notifier | None:
        task = self.db.get_task(msg.task_id) if msg.task_id is not None else None
        project = self.db.get_project(task.project_id) if task else None
        return self._notifier_factory(project) if project else None

    async def _on_recover(self, task: Task) -> None:
        """A killed step may have left the clone half-edited: put it back on the task's last good commit."""
        project = self.db.get_project(task.project_id)
        sha = task.head_commit or task.base_commit
        if project is None or sha is None or not self.workspace.clone_path(project, task).exists():
            return
        try:
            await self.workspace.reset_to(project, task, sha)
        except GitError as e:
            log.warning("could not reset the clone of task %s on recovery: %s", task.id, e)

    # ---- lifecycle ----

    async def run(self, stop: asyncio.Event) -> None:
        if self.config.githost == "fake-file":
            log.warning("TEST-ONLY fake git host active: pull requests go to %s, not GitHub", self.config.fake_githost_path)
        self.db.migrate()
        await self.engine.recover()
        self._stop = stop
        await self.api.start()
        engine = asyncio.create_task(self.engine.run_forever(stop), name="engine")
        side = [
            asyncio.create_task(self._outbox_loop(stop), name="outbox"),
            asyncio.create_task(self._purge_loop(stop), name="purge"),
            asyncio.create_task(self._watch_socket(stop), name="socket"),
        ]
        try:
            await stop.wait()
            if not self._socket_lost:  # that is no wish of the user: clients should start a new service
                await self.api.announce_stop()
        finally:
            engine.cancel()  # interrupts a running attempt; the task keeps its state and the step re-runs
            for t in side:
                t.cancel()
            await asyncio.gather(engine, *side, return_exceptions=True)
            await self.api.stop()
            if self._http is not None:
                await self._http.aclose()

    def close(self) -> None:
        self.db.close()

    async def _watch_socket(self, stop: asyncio.Event) -> None:
        """Nobody can reach a service without its socket (a logout removes the runtime directory), and its lock
        would keep a new one from starting: quit."""

        def identity() -> tuple[int, int] | None:
            try:
                st = os.stat(self.config.socket_path)
            except OSError:
                return None
            return st.st_dev, st.st_ino

        ours = identity()
        while ours is not None and identity() == ours:
            await asyncio.sleep(SOCKET_CHECK_S)
        self._socket_lost = True
        log.warning("the socket %s is gone, stopping", self.config.socket_path)
        stop.set()

    async def _outbox_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.outbox.run_once()
            except Exception:
                log.exception("outbox dispatch failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self.outbox_interval_s)

    async def _purge_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                self.db.purge_logs(datetime.now(timezone.utc), self.config.log_retention_days)
            except Exception:
                log.exception("log purge failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), PURGE_INTERVAL_S)

    # ---- ServiceFacade ----

    async def list_projects(self) -> list[Project]:
        return self.db.list_projects()

    async def save_project(self, project: Project, checks: list[Check]) -> Project:
        try:
            project = Project.model_validate(project.model_dump())  # re-run the step validators
        except ValueError as e:
            raise ApiError("validation_error", str(e)) from None
        if (problem := remote_url_problem(project.remote_url)) is not None:
            raise ApiError("validation_error", problem)
        try:
            resolve_ro_paths([Path(p) for p in project.sandbox_ro_paths], protected=self.private_dirs)
        except SandboxError as e:
            raise ApiError("validation_error", str(e)) from None
        unsupported = [s.value for s in project.enabled_steps if s not in STAGE1_STEPS]
        if unsupported:
            raise ApiError("validation_error", f"шаги пока не поддерживаются: {unsupported}")
        if project.id is not None and self.db.get_project(project.id) is None:
            raise ApiError("not_found", f"project {project.id} not found")
        try:
            project = self.redactor.known_model(project)
            checks = [self.redactor.known_model(c) for c in checks]
            saved = self.db.save_project(project)
            self.db.save_checks(saved.id, [c.model_copy(update={"project_id": saved.id}) for c in checks])  # type: ignore[arg-type]
        except _NOT_STORED as e:
            same = next((p for p in self.db.list_projects(include_archived=True) if p.name == project.name), None)
            if same is not None and same.id != project.id:
                where = " в архиве" if same.archived else ""
                raise ApiError("validation_error", f"проект с именем {project.name} уже есть{where}") from None
            raise _not_stored("проект", e) from None
        return saved

    async def archive_project(self, project_id: int) -> None:
        self._project(project_id)
        self.db.archive_project(project_id)

    async def list_checks(self, project_id: int) -> list[Check]:
        self._project(project_id)
        return self.db.list_checks(project_id)

    async def list_agents(self, project_id: int) -> list[Agent]:
        self._project(project_id)
        return self.db.list_agents(project_id)

    async def save_agent(self, agent: Agent) -> Agent:
        self._project(agent.project_id)
        try:
            return self.db.save_agent(self.redactor.known_model(agent))
        except _NOT_STORED as e:
            raise _not_stored("агент", e) from None

    async def list_tasks(self, project_id: int | None = None, state: TaskState | None = None) -> list[Task]:
        return [self.engine.with_waiting(t) for t in self.db.list_tasks(project_id, state)]

    async def get_task(self, task_id: int) -> TaskDetail:
        task = self._task(task_id)
        errors, omitted = self.db.bounded_errors(task_id, open_only=True)
        return TaskDetail(task=self.engine.with_waiting(task), attempts=self.db.list_attempts(task_id), open_findings=errors,
                          open_findings_omitted=omitted)

    async def add_task(
        self, project_id: int, title: str, description: str, acceptance_criteria: list[str]
    ) -> Task:
        project = self._project(project_id)
        if project.archived:
            raise ApiError("invalid_state", f"project {project.name} is archived")
        criteria = [c.strip() for c in acceptance_criteria if c.strip()]
        if not criteria:
            raise ApiError("validation_error", "нужен хотя бы один критерий приёмки")
        if not title.strip():
            raise ApiError("validation_error", "нужен заголовок задачи")
        task = self.db.add_task(self.redactor.known_model(
            Task(project_id=project_id, title=title.strip(), description=description, acceptance_criteria=criteria)
        ))
        self.bus.publish(TASK_CHANGED, task)
        return task

    async def stop_task(self, task_id: int) -> Task:
        return await self.engine.stop_task(task_id)

    async def resume_task(self, task_id: int) -> Task:
        return await self.engine.resume_task(task_id)

    async def retry_task(self, task_id: int) -> Task:
        return await self.engine.retry_task(task_id)

    async def task_errors(self, task_id: int) -> list[ErrorReport]:
        self._task(task_id)
        found, omitted = self.db.bounded_errors(task_id)
        errors = ErrorList(found)
        errors.omitted = omitted
        return errors

    async def read_log(self, attempt_id: int, from_seq: int, limit: int) -> LogPage:
        attempt = self.db.get_attempt(attempt_id)
        if attempt is None:
            raise ApiError("not_found", f"attempt {attempt_id} not found")
        lines = self.db.read_log(attempt_id, from_seq, limit)
        next_seq = lines[-1].seq + 1 if lines else from_seq
        return LogPage(lines=lines, next_seq=next_seq, attempt_status=attempt.status)

    # ---- history ----

    async def get_attempt(self, attempt_id: int) -> AttemptDetail:
        attempt = self.db.attempt_detail(attempt_id)
        if attempt is None:
            raise ApiError("not_found", f"attempt {attempt_id} not found")
        return attempt

    async def read_events(self, attempt_id: int, from_seq: int, limit: int, file: str | None = None) -> EventPage:
        if self.db.get_attempt(attempt_id) is None:
            raise ApiError("not_found", f"attempt {attempt_id} not found")
        events = self.db.read_events(attempt_id, from_seq, limit, file)
        return EventPage(events=events, next_seq=events[-1].seq + 1 if events else from_seq)

    async def list_commits(self, task_id: int) -> list[CommitRecord]:
        self._task(task_id)
        return self.db.list_commits(task_id)

    async def get_commit(self, sha: str) -> CommitDetail:
        if not re.fullmatch(r"[0-9a-f]{7,64}", sha):
            raise ApiError("validation_error", "нужно не меньше 7 знаков SHA")
        found = self.db.find_commits(sha)
        if not found:
            raise ApiError("not_found", f"commit {sha} not found")
        if len(found) > 1:
            raise ApiError("validation_error", f"SHA {sha} неоднозначен")
        return found[0]

    async def list_history(
        self, project_id: int | None = None, task_id: int | None = None, agent: str | None = None,
        kind: HistoryKind | None = None, security: bool | None = None, cursor: str | None = None,
        limit: int = HISTORY_DEFAULT_LIMIT,
    ) -> HistoryPage:
        try:
            items, next_cursor = self.db.list_history(project_id, task_id, agent, kind, security, cursor, limit)
        except ValueError as e:
            raise ApiError("validation_error", str(e)) from None
        return HistoryPage(items=items, next_cursor=next_cursor)

    async def error_context(self, finding_id: int) -> ErrorContext:
        room = MAX_REPLY_BYTES - 1024 * 1024  # the rest is the envelope
        context = self.db.error_context(finding_id, ERROR_CONTEXT_MAX_EVENTS, room)
        if context is None:
            raise ApiError("not_found", f"finding {finding_id} not found")
        return context

    # ---- service control ----

    async def service_status(self) -> ServiceStatus:
        running = self.engine.running
        problems = [f"не установлено: {name}" for name in missing_programs()]
        if find_claude(self.config.claude_bin) is None:
            problems.append(f"не найден claude: {self.config.claude_bin}")
        return ServiceStatus(
            pid=os.getpid(), version=self.api.service_version, protocol=PROTOCOL_VERSION, started_at=self.started_at,
            running_task_id=running[0] if running else None, running_attempt_id=running[1] if running else None,
            problems=problems, missing_tokens=[name for name in TOKENS if not os.environ.get(name)],
            env_path=str(self.env_file),
        )

    async def stop_service(self, force: bool) -> None:
        if self.engine.running is not None and not force:
            raise ApiError("invalid_state", f"идёт шаг задачи #{self.engine.running[0]}, он будет прерван и начнётся заново")
        if self._stop is not None:
            asyncio.get_running_loop().call_later(STOP_DELAY_S, self._stop.set)

    # ---- lookups ----

    def _project(self, project_id: int) -> Project:
        project = self.db.get_project(project_id)
        if project is None:
            raise ApiError("not_found", f"project {project_id} not found")
        return project

    def _task(self, task_id: int) -> Task:
        task = self.db.get_task(task_id)
        if task is None:
            raise ApiError("not_found", f"task {task_id} not found")
        return task
