"""Unix-socket JSON-lines protocol: wire models, constants and the service facade."""

from __future__ import annotations

import json
from typing import Any, Protocol

from pydantic import BaseModel, Field, StrictInt, ValidationError

from agent_orchestrator.models import (
    Agent,
    Attempt,
    AttemptDetail,
    AttemptEvent,
    AttemptStatus,
    Check,
    CommitDetail,
    CommitRecord,
    ErrorContext,
    ErrorReport,
    HistoryItem,
    HistoryKind,
    LogLine,
    Project,
    ServiceStatus,
    Task,
    TaskState,
)

PROTOCOL_VERSION = 2

# One message is one line. Requests are small; a reply may carry a 2 MB diff, a prompt that quotes it
# and agent events, all of which JSON escaping makes longer.
MAX_REQUEST_BYTES = 1024 * 1024
MAX_REPLY_BYTES = 64 * 1024 * 1024

# Methods
PROJECT_LIST = "project.list"
PROJECT_SAVE = "project.save"
PROJECT_ARCHIVE = "project.archive"
CHECK_LIST = "check.list"  # params: project_id -> {"checks": [Check, ...]} in run order
AGENT_LIST = "agent.list"
AGENT_SAVE = "agent.save"
TASK_LIST = "task.list"
TASK_GET = "task.get"
TASK_ADD = "task.add"
TASK_STOP = "task.stop"
TASK_RESUME = "task.resume"
TASK_RETRY = "task.retry"
TASK_ERRORS = "task.errors"  # task_id -> {"errors": [ErrorReport, ...], "omitted": int}, most severe first
LOG_READ = "log.read"
SUBSCRIBE = "subscribe"
ATTEMPT_GET = "attempt.get"  # attempt_id -> AttemptDetail
ATTEMPT_EVENTS = "attempt.events"  # attempt_id, from_seq=0 (inclusive), limit, file=None -> EventPage
COMMIT_LIST = "commit.list"  # task_id -> {"commits": [CommitRecord, ...]}, oldest first
COMMIT_GET = "commit.get"  # sha (unique prefix, at least 7 hex digits) -> CommitDetail
HISTORY_LIST = "history.list"  # all optional: project_id, task_id, agent, kind, security, cursor, limit -> HistoryPage
ERROR_CONTEXT = "error.context"  # finding_id -> ErrorContext
SERVICE_STATUS = "service.status"  # -> ServiceStatus
SERVICE_STOP = "service.stop"  # force=False -> {}
METHODS = (
    PROJECT_LIST, PROJECT_SAVE, PROJECT_ARCHIVE, CHECK_LIST, AGENT_LIST, AGENT_SAVE, TASK_LIST, TASK_GET,
    TASK_ADD, TASK_STOP, TASK_RESUME, TASK_RETRY, TASK_ERRORS, LOG_READ, SUBSCRIBE,
    ATTEMPT_GET, ATTEMPT_EVENTS, COMMIT_LIST, COMMIT_GET, HISTORY_LIST, ERROR_CONTEXT, SERVICE_STATUS, SERVICE_STOP,
)

# Events
TASK_CHANGED = "task_changed"
ATTEMPT_CHANGED = "attempt_changed"
LOG = "log"
SERVICE_STOPPING = "service_stopping"  # no data; the service goes down on purpose, its clients must not restart it
HELLO = "hello"
EVENTS = (TASK_CHANGED, ATTEMPT_CHANGED, LOG, SERVICE_STOPPING, HELLO)

# Error codes
BAD_REQUEST = "bad_request"
UNKNOWN_METHOD = "unknown_method"
NOT_FOUND = "not_found"
INVALID_STATE = "invalid_state"
VALIDATION_ERROR = "validation_error"
INTERNAL = "internal"
ERROR_CODES = (BAD_REQUEST, UNKNOWN_METHOD, NOT_FOUND, INVALID_STATE, VALIDATION_ERROR, INTERNAL)

LOG_READ_DEFAULT_LIMIT = 500
LOG_READ_MAX_LIMIT = 5000
EVENTS_READ_DEFAULT_LIMIT = 100
EVENTS_READ_MAX_LIMIT = 500
HISTORY_DEFAULT_LIMIT = 50
HISTORY_MAX_LIMIT = 200
ERROR_CONTEXT_MAX_EVENTS = 100  # ErrorContext.file_events; the rest comes from attempt.events with `file`


class ProtocolError(Exception):
    """A line on the wire could not be parsed as a protocol message."""


class ApiError(Exception):
    """Expected error raised by facade methods; mapped to an error response."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class Request(BaseModel):
    id: StrictInt
    method: str
    params: dict[str, Any] = Field(default_factory=dict)


class ErrorBody(BaseModel):
    code: str
    message: str


class Response(BaseModel):
    id: StrictInt | None  # null when the request line itself could not be parsed
    result: Any = None
    error: ErrorBody | None = None


class Event(BaseModel):
    event: str
    data: dict[str, Any] = Field(default_factory=dict)


Message = Request | Response | Event


def hello_event(service_version: str) -> Event:
    return Event(event=HELLO, data={"protocol": PROTOCOL_VERSION, "service_version": service_version})


def encode(msg: Message) -> bytes:
    data = msg.model_dump(mode="json")
    if isinstance(msg, Response):
        if msg.error is None:
            del data["error"]
        else:
            del data["result"]
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


def decode(line: bytes | str) -> Message:
    try:
        text = line.decode("utf-8") if isinstance(line, bytes) else line
        obj = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"invalid JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise ProtocolError("message must be a JSON object")
    if "method" in obj:
        model: type[BaseModel] = Request
    elif "event" in obj:
        model = Event
    elif "id" in obj:
        model = Response
    else:
        raise ProtocolError("message is neither request, response nor event")
    try:
        return model.model_validate(obj)  # type: ignore[return-value]
    except ValidationError as exc:
        raise ProtocolError(f"invalid {model.__name__}: {exc}") from exc


class TaskDetail(BaseModel):
    task: Task
    attempts: list[Attempt] = Field(default_factory=list)
    open_findings: list[ErrorReport] = Field(default_factory=list)  # most severe first
    open_findings_omitted: int = 0  # left out to bound the reply


class ErrorList(list[ErrorReport]):
    """What `task_errors` returns when it had to leave some out to bound the reply; a plain list omits none."""

    omitted: int = 0


class LogPage(BaseModel):
    lines: list[LogLine]
    next_seq: int
    attempt_status: AttemptStatus  # lets followers stop once the log is drained and the attempt is over


class EventPage(BaseModel):
    events: list[AttemptEvent]
    next_seq: int  # pass as from_seq; a page may be short to bound its size, only an empty one means the end


class HistoryPage(BaseModel):
    items: list[HistoryItem]
    next_cursor: str | None = None  # opaque; None: this was the last page


class ServiceFacade(Protocol):
    async def list_projects(self) -> list[Project]: ...
    async def save_project(self, project: Project, checks: list[Check]) -> Project: ...
    async def archive_project(self, project_id: int) -> None: ...
    async def list_checks(self, project_id: int) -> list[Check]: ...
    async def list_agents(self, project_id: int) -> list[Agent]: ...
    async def save_agent(self, agent: Agent) -> Agent: ...
    async def list_tasks(
        self, project_id: int | None = None, state: TaskState | None = None
    ) -> list[Task]: ...
    async def get_task(self, task_id: int) -> TaskDetail: ...
    async def add_task(
        self, project_id: int, title: str, description: str, acceptance_criteria: list[str]
    ) -> Task: ...
    async def stop_task(self, task_id: int) -> Task: ...
    async def resume_task(self, task_id: int) -> Task: ...
    async def retry_task(self, task_id: int) -> Task: ...
    async def task_errors(self, task_id: int) -> list[ErrorReport]: ...
    async def read_log(self, attempt_id: int, from_seq: int, limit: int) -> LogPage: ...
    async def get_attempt(self, attempt_id: int) -> AttemptDetail: ...
    async def read_events(
        self, attempt_id: int, from_seq: int, limit: int, file: str | None = None
    ) -> EventPage: ...
    async def list_commits(self, task_id: int) -> list[CommitRecord]: ...
    async def get_commit(self, sha: str) -> CommitDetail: ...
    async def list_history(
        self, project_id: int | None = None, task_id: int | None = None, agent: str | None = None,
        kind: HistoryKind | None = None, security: bool | None = None, cursor: str | None = None,
        limit: int = HISTORY_DEFAULT_LIMIT,
    ) -> HistoryPage: ...
    async def error_context(self, finding_id: int) -> ErrorContext: ...
    async def service_status(self) -> ServiceStatus: ...
    async def stop_service(self, force: bool) -> None: ...
