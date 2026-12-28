"""Fake ServiceFacade for API/CLI tests: canned data, records calls."""

from __future__ import annotations

from typing import Any

from agent_orchestrator.api.protocol import ApiError, LogPage, TaskDetail
from agent_orchestrator.models import (
    Agent, Attempt, AttemptStatus, AttributionKind, Check, ErrorReport, FindingStatus, LogLine, LogStream, Project,
    Role, Severity, Step, Task, TaskState,
)

SECRET = "hunter2-secret"


def make_task(task_id: int = 1, state: TaskState = TaskState.QUEUED, paused: bool = False) -> Task:
    return Task(id=task_id, project_id=1, title="Add login", description="Do it",
                acceptance_criteria=["works"], state=state, paused=paused)


def make_error(**kw: Any) -> ErrorReport:
    base: dict[str, Any] = dict(
        finding_id=1, severity=Severity.high, title="Null deref", scenario="open /x with empty body",
        detail="crashes with TypeError", file="app/x.py", line=12, snippet="return a.b",
        attribution=AttributionKind.blame, introduced_commit="abcdef1234567", commit_subject="dev: add x",
        introduced_attempt_id=5, introduced_step=Step.DEV, introduced_attempt_number=2,
        introduced_agent_name="dev-1", introduced_agent_role=Role.dev, introduced_agent_model="sonnet",
        attempt_id=7, attempt_step=Step.REVIEW, attempt_number=1, status=FindingStatus.open,
        task_id=1, task_title="Add login",
    )
    base.update(kw)
    return ErrorReport(**base)


class FakeFacade:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.projects = [Project(id=1, name="demo", repo="o/r", remote_url="u")]
        self.agents: list[Agent] = []
        self.errors = [make_error()]
        self.log_lines: list[LogLine] = []
        self.fail_with: Exception | None = None
        self.attempt_status = AttemptStatus.running

    def _rec(self, name: str, *a: Any, **kw: Any) -> None:
        self.calls.append((name, a, kw))
        if self.fail_with is not None:
            raise self.fail_with

    async def list_projects(self) -> list[Project]:
        self._rec("list_projects")
        return self.projects

    async def save_project(self, project: Project, checks: list[Check]) -> Project:
        self._rec("save_project", project, checks)
        saved = project.model_copy(update={"id": project.id or 1})
        self.projects = [x for x in self.projects if x.id != saved.id] + [saved]
        return saved

    async def archive_project(self, project_id: int) -> None:
        self._rec("archive_project", project_id)

    async def list_checks(self, project_id: int) -> list[Check]:
        self._rec("list_checks", project_id)
        return []

    async def list_agents(self, project_id: int) -> list[Agent]:
        self._rec("list_agents", project_id)
        return self.agents

    async def save_agent(self, agent: Agent) -> Agent:
        self._rec("save_agent", agent)
        saved = agent.model_copy(update={"id": agent.id or len(self.agents) + 1})
        self.agents = [a for a in self.agents if a.id != saved.id] + [saved]
        return saved

    async def list_tasks(self, project_id: int | None = None, state: TaskState | None = None) -> list[Task]:
        self._rec("list_tasks", project_id, state)
        return [make_task(1, state or TaskState.DEV)]

    async def get_task(self, task_id: int) -> TaskDetail:
        self._rec("get_task", task_id)
        if task_id == 404:
            raise ApiError("not_found", "no such task")
        att = Attempt(id=7, task_id=task_id, step=Step.DEV, number=1)
        return TaskDetail(task=make_task(task_id), attempts=[att], open_findings=self.errors)

    async def add_task(self, project_id: int, title: str, description: str,
                       acceptance_criteria: list[str]) -> Task:
        self._rec("add_task", project_id, title, description, acceptance_criteria)
        return Task(id=9, project_id=project_id, title=title, description=description,
                    acceptance_criteria=acceptance_criteria)

    async def stop_task(self, task_id: int) -> Task:
        self._rec("stop_task", task_id)
        return make_task(task_id, paused=True)

    async def resume_task(self, task_id: int) -> Task:
        self._rec("resume_task", task_id)
        return make_task(task_id)

    async def retry_task(self, task_id: int) -> Task:
        self._rec("retry_task", task_id)
        if task_id == 409:
            raise ApiError("invalid_state", "task is not blocked")
        return make_task(task_id)

    async def task_errors(self, task_id: int) -> list[ErrorReport]:
        self._rec("task_errors", task_id)
        return self.errors

    async def read_log(self, attempt_id: int, from_seq: int, limit: int) -> LogPage:
        self._rec("read_log", attempt_id, from_seq, limit)
        lines = [ln for ln in self.log_lines if ln.attempt_id == attempt_id and ln.seq >= from_seq][:limit]
        return LogPage(lines=lines, next_seq=lines[-1].seq + 1 if lines else from_seq,
                       attempt_status=self.attempt_status)


def log_line(seq: int, attempt_id: int = 7) -> LogLine:
    return LogLine(attempt_id=attempt_id, seq=seq, stream=LogStream.stdout, text=f"line {seq}")
