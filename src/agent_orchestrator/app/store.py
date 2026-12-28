"""What the window knows: the last answers of the service, kept for reading while it is unreachable."""

from __future__ import annotations

from collections.abc import Callable
from importlib import metadata
from typing import Any

from PySide6.QtCore import QObject, Signal

from agent_orchestrator.api import protocol as p
from agent_orchestrator.models import (
    Agent, Attempt, AttemptStatus, Project, Role, ServiceStatus, Task, TaskState,
)

from .bridge import Bridge, Failure
from .session import Link, LinkState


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
        self.agents: dict[int, list[Agent]] = {}
        self.tasks: dict[int, Task] = {}
        self.running: Attempt | None = None  # while offline: the last one known, see `busy_with`
        self.status: ServiceStatus | None = None
        self.status_error = ""
        self.loaded = False  # the task list was received at least once
        self.load_error = ""
        bridge.link_changed.connect(self._on_link)
        bridge.event.connect(self._on_event)
        if self.online:
            self.reload()

    @property
    def online(self) -> bool:
        return self.link.link == Link.online

    def busy_with(self, task_id: int | None) -> bool:
        """The task's step is running right now. Offline nobody can tell, so this is False."""
        return self.online and self.running is not None and self.running.task_id == task_id

    @property
    def version_differs(self) -> bool:
        """Same protocol, another build."""
        mine, theirs = app_version(), self.link.service_version
        return self.online and bool(mine and theirs) and mine != theirs

    def project_name(self, project_id: int) -> str:
        project = self.projects.get(project_id)
        return project.name if project else f"проект {project_id}"

    def lacks_security_agent(self, project_id: int) -> bool:
        agents = self.agents.get(project_id)
        return agents is not None and not any(a.active and a.role == Role.security for a in agents)

    def needs_human(self) -> list[Task]:
        return [t for t in self.tasks.values() if t.state in (TaskState.BLOCKED, TaskState.HUMAN)]

    # ---- loading ----

    def reload(self) -> None:
        self.reload_projects()
        self.reload_tasks()
        self.reload_status()

    def reload_projects(self) -> None:
        def ok(projects: list[Project]) -> None:
            self.projects = {x.id: x for x in projects if x.id is not None and not x.archived}
            self.projects_changed.emit()
            for project_id in self.projects:
                self.reload_agents(project_id)

        self.bridge.request(self, p.PROJECT_LIST, {}, _list("projects", Project), ok, self._load_failed)

    def reload_agents(self, project_id: int) -> None:
        def ok(agents: list[Agent]) -> None:
            self.agents[project_id] = agents
            self.agents_changed.emit(project_id)

        self.bridge.request(self, p.AGENT_LIST, {"project_id": project_id}, _list("agents", Agent), ok)

    def reload_tasks(self) -> None:
        def ok(tasks: list[Task]) -> None:
            self.tasks = {t.id: t for t in tasks if t.id is not None}
            self.loaded, self.load_error = True, ""
            self.loaded_changed.emit()
            self.tasks_changed.emit()

        self.bridge.request(self, p.TASK_LIST, {}, _list("tasks", Task), ok, self._load_failed)

    def _load_failed(self, failure: Failure) -> None:
        self.load_error = failure.text
        self.loaded_changed.emit()

    def reload_status(self) -> None:
        def ok(status: ServiceStatus) -> None:
            self.status, self.status_error = status, ""
            self.status_changed.emit()
            if status.running_task_id is None:
                self._set_running(None)
            else:
                self.bridge.request(self, p.TASK_GET, {"task_id": status.running_task_id},
                                    p.TaskDetail.model_validate, lambda d: self._running_from(d.attempts))

        def failed(failure: Failure) -> None:
            self.status_error = failure.text
            self.status_changed.emit()

        self.bridge.request(self, p.SERVICE_STATUS, {}, ServiceStatus.model_validate, ok, failed)

    def _running_from(self, attempts: list[Attempt]) -> None:
        self._set_running(next((a for a in attempts if a.status == AttemptStatus.running), None))

    def _set_running(self, attempt: Attempt | None) -> None:
        if attempt != self.running:
            self.running = attempt
            self.running_changed.emit()

    # ---- live updates ----

    def _on_link(self, state: LinkState) -> None:
        self.link = state
        self.link_changed.emit()
        if self.online:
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

    def _on_event(self, event: p.Event) -> None:
        try:
            if event.event == p.TASK_CHANGED:
                task = Task.model_validate(event.data)
                if task.project_id not in self.projects:
                    self.reload_projects()  # projects have no events of their own
                self.put_task(task)
            elif event.event == p.ATTEMPT_CHANGED:
                attempt = Attempt.model_validate(event.data)
                if attempt.status == AttemptStatus.running:
                    self._set_running(attempt)
                elif self.running is not None and self.running.id == attempt.id:
                    self._set_running(None)
                self.attempt_changed.emit(attempt)
        except ValueError:
            return
