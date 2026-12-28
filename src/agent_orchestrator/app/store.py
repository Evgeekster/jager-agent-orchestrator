"""What the window knows: the last answers of the service, kept for reading while it is unreachable."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from importlib import metadata
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal

from agent_orchestrator.api import protocol as p
from agent_orchestrator.models import (
    Agent, Attempt, AttemptStatus, Project, Role, ServiceStatus, Step, Task, TaskState, utcnow,
)

from .bridge import Bridge, Failure
from .session import Link, LinkState
from .steps import doubts, missing_roles, waits_for_network


def app_version() -> str:
    try:
        return metadata.version("agent-orchestrator")
    except metadata.PackageNotFoundError:
        return ""


def _list(key: str, model: Any) -> Callable[[Any], list[Any]]:
    return lambda reply: [model.model_validate(x) for x in reply[key]]


class Store(QObject):
    link_changed = Signal()
    projects_changed = Signal()
    agents_changed = Signal(int)  # project id
    tasks_changed = Signal()
    task_changed = Signal(int)
    attempt_changed = Signal(object)  # Attempt
    running_changed = Signal()
    status_changed = Signal()
    loaded_changed = Signal()

    def __init__(self, bridge: Bridge, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self.link = bridge.link
        self.projects: dict[int, Project] = {}
        self.projects_loaded = False
        self._unknown: set[int] = set()  # projects already looked for in vain: archived ones, as a rule
        self.agents: dict[int, list[Agent]] = {}
        self.agents_error: dict[int, str] = {}
        self.tasks: dict[int, Task] = {}
        self.running: Attempt | None = None  # the last one known, see `current`
        self.current = False  # `running` was confirmed since the last connection
        self._doubts: dict[int, tuple[datetime, dict[Step, str]]] = {}  # of HUMAN tasks, as of `updated_at`
        self._checking = False
        self.status: ServiceStatus | None = None
        self.status_error = ""
        self.loaded = False  # the task list was received at least once
        self.load_error = ""
        self._waits: set[int] = set()  # tasks shown as waiting for the network
        self._wait_over = QTimer(self)
        self._wait_over.setSingleShot(True)
        self._wait_over.timeout.connect(self._end_waits)
        self.tasks_changed.connect(self._watch_waits)
        bridge.link_changed.connect(self._on_link)
        bridge.event.connect(self._on_event)
        if self.online:
            self.reload()

    @property
    def online(self) -> bool:
        return self.link.link == Link.online

    def busy_with(self, task_id: int | None) -> bool:
        """The task's step is running right now. False while nobody can tell."""
        return self.current and self.running is not None and self.running.task_id == task_id

    @property
    def version_differs(self) -> bool:
        """Same protocol, another build."""
        mine, theirs = app_version(), self.link.service_version
        return self.online and bool(mine and theirs) and mine != theirs

    def project_name(self, project_id: int) -> str:
        project = self.projects.get(project_id)
        return project.name if project else f"проект {project_id}"

    def missing_roles(self, project_id: int | None, task: Task | None = None) -> list[tuple[Step, Role]]:
        """Empty while the agents of the project are not known."""
        agents = self.agents.get(project_id or 0)
        return missing_roles(self.projects.get(project_id or 0), agents, task) if agents is not None else []

    def is_archived(self, task: Task) -> bool:
        return self.projects_loaded and task.project_id not in self.projects

    def needs_human(self) -> list[Task]:
        return [t for t in self.tasks.values()
                if t.state in (TaskState.BLOCKED, TaskState.HUMAN) and not self.is_archived(t)]

    def without_network(self) -> list[Task]:
        return [t for t in self.tasks.values() if waits_for_network(t, self.busy_with(t.id)) and not self.is_archived(t)]

    def _watch_waits(self) -> None:
        """The service says nothing when the time of the next attempt comes while it is busy with another task."""
        waits = {t.id: t.waiting_until for t in self.tasks.values() if t.id is not None and waits_for_network(t)}
        self._waits = set(waits)
        if waits:
            left = (min(at for at in waits.values() if at is not None) - utcnow()).total_seconds()
            self._wait_over.start(min(max(int(left * 1000), 0) + 50, 3_600_000))
        else:
            self._wait_over.stop()

    def _end_waits(self) -> None:
        over = [i for i in self._waits if (task := self.tasks.get(i)) is None or not waits_for_network(task)]
        self.tasks_changed.emit()
        for task_id in over:
            self.task_changed.emit(task_id)

    def doubts(self, task: Task) -> dict[Step, str]:
        """For a HUMAN task: steps not proven to have passed on its commit; empty while that is not known."""
        at, found = self._doubts.get(task.id or 0, (None, {}))
        return found if at == task.updated_at else {}

    # ---- loading ----

    def reload(self) -> None:
        self.reload_projects()
        self.reload_tasks()
        self.reload_status()

    def reload_projects(self) -> None:
        def ok(projects: list[Project]) -> None:
            self.projects = {x.id: x for x in projects if x.id is not None and not x.archived}
            self.projects_loaded = True
            self.projects_changed.emit()
            for project_id in self.projects:
                self.reload_agents(project_id)

        self.bridge.request(self, p.PROJECT_LIST, {}, _list("projects", Project), ok, self._load_failed)

    def reload_agents(self, project_id: int) -> None:
        def ok(agents: list[Agent]) -> None:
            self.agents[project_id] = agents
            self.agents_error.pop(project_id, None)
            self.agents_changed.emit(project_id)

        def failed(failure: Failure) -> None:
            self.agents_error[project_id] = failure.text
            self.agents_changed.emit(project_id)

        self.bridge.request(self, p.AGENT_LIST, {"project_id": project_id}, _list("agents", Agent), ok, failed)

    def reload_tasks(self) -> None:
        def ok(tasks: list[Task]) -> None:
            self.tasks = {t.id: t for t in tasks if t.id is not None}
            self.loaded, self.load_error = True, ""
            self.loaded_changed.emit()
            self.tasks_changed.emit()
            self._look_into_finished()

        self.bridge.request(self, p.TASK_LIST, {}, _list("tasks", Task), ok, self._load_failed)

    def _load_failed(self, failure: Failure) -> None:
        self.load_error = failure.text
        self.loaded_changed.emit()

    def _look_into_finished(self) -> None:
        """Read the attempts of tasks that wait for a merge: the list must not call unchecked work ready."""
        want = {t.id: t.updated_at for t in self.tasks.values()
                if t.id is not None and t.state == TaskState.HUMAN and not self.is_archived(t)
                and self._doubts.get(t.id, (None,))[0] != t.updated_at}
        if self._checking or not want or not self.online:
            return
        self._checking = True

        async def work(session: Any) -> dict[int, tuple[datetime, dict[Step, str]]]:
            found = {}
            for task_id, at in want.items():
                try:
                    d = p.TaskDetail.model_validate(await session.call(p.TASK_GET, task_id=task_id))
                except p.ApiError:
                    continue  # asked again when the task changes or the list is read
                found[task_id] = (at, doubts(d.task, d.attempts))
            return found

        def ok(found: dict[int, tuple[datetime, dict[Step, str]]]) -> None:
            self._checking = False
            self._doubts |= found
            self.tasks_changed.emit()
            if found:
                self._look_into_finished()  # what has changed meanwhile

        def failed(_: Failure) -> None:
            self._checking = False

        self.bridge.run(self, work, ok, failed)

    def reload_status(self) -> None:
        def ok(status: ServiceStatus) -> None:
            self.status, self.status_error = status, ""
            self.status_changed.emit()
            if status.running_task_id is None:
                self._set_running(None, True)
            else:
                self.bridge.request(self, p.TASK_GET, {"task_id": status.running_task_id},
                                    p.TaskDetail.model_validate, lambda d: self._running_from(d.attempts))

        def failed(failure: Failure) -> None:
            self.status_error = failure.text
            self.status_changed.emit()

        self.bridge.request(self, p.SERVICE_STATUS, {}, ServiceStatus.model_validate, ok, failed)

    def _running_from(self, attempts: list[Attempt]) -> None:
        self._set_running(next((a for a in attempts if a.status == AttemptStatus.running), None), True)

    def _set_running(self, attempt: Attempt | None, current: bool) -> None:
        if (attempt, current) != (self.running, self.current):
            self.running, self.current = attempt, current
            self.running_changed.emit()

    # ---- live updates ----

    def _on_link(self, state: LinkState) -> None:
        self.link = state
        if not self.online:
            self.current = False
        self.link_changed.emit()
        if self.online:
            self._unknown.clear()
            self.reload()

    def put_task(self, task: Task) -> None:
        assert task.id is not None
        old = self.tasks.get(task.id)
        if old is not None and old.updated_at > task.updated_at:
            return  # an answer that was overtaken by an event
        if old == task:
            return  # telling about it would make the card, which reports what it read, read again forever
        self.tasks[task.id] = task
        self.tasks_changed.emit()
        self.task_changed.emit(task.id)
        self._look_into_finished()

    def _on_event(self, event: p.Event) -> None:
        try:
            if event.event == p.TASK_CHANGED:
                task = Task.model_validate(event.data)
                if task.project_id not in self.projects and task.project_id not in self._unknown:
                    self._unknown.add(task.project_id)
                    self.reload_projects()  # projects have no events of their own
                self.put_task(task)
            elif event.event == p.ATTEMPT_CHANGED:
                attempt = Attempt.model_validate(event.data)
                if attempt.status == AttemptStatus.running:
                    self._set_running(attempt, True)
                elif self.running is not None and self.running.id == attempt.id:
                    self._set_running(None, True)
                self.attempt_changed.emit(attempt)
        except ValueError:
            return
