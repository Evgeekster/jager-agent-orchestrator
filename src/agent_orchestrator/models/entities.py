"""Shared enums and pydantic entities (DB rows and step/transition value objects)."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, AwareDatetime, BaseModel, Field, field_validator



def utcnow() -> datetime:
    return datetime.now(UTC)


# Rejects naive datetimes; normalizes aware ones to UTC.
UtcDatetime = Annotated[AwareDatetime, AfterValidator(lambda d: d.astimezone(UTC))]


class TaskState(StrEnum):
    QUEUED = "QUEUED"
    TESTS = "TESTS"
    DEV = "DEV"
    CHECKS = "CHECKS"
    REVIEW = "REVIEW"
    SECURITY = "SECURITY"
    QA = "QA"
    PUBLISH = "PUBLISH"
    HUMAN = "HUMAN"
    BLOCKED = "BLOCKED"


class Step(StrEnum):
    TESTS = "TESTS"
    DEV = "DEV"
    CHECKS = "CHECKS"
    REVIEW = "REVIEW"
    SECURITY = "SECURITY"
    QA = "QA"
    PUBLISH = "PUBLISH"


class Outcome(StrEnum):
    ok = "ok"
    fail = "fail"
    crash = "crash"


class Severity(StrEnum):
    critical = "critical"
    high = "high"
    medium = "medium"
    low = "low"

    @property
    def blocking(self) -> bool:
        return self in (Severity.critical, Severity.high)


class Role(StrEnum):
    planner = "planner"
    tester = "tester"
    dev = "dev"
    reviewer = "reviewer"
    security = "security"
    qa = "qa"

    @property
    def read_only(self) -> bool:
        return self in (Role.reviewer, Role.security)


class LogStream(StrEnum):
    stdout = "stdout"
    stderr = "stderr"
    system = "system"


class AttemptStatus(StrEnum):
    running = "running"
    finished = "finished"
    interrupted = "interrupted"


class FindingStatus(StrEnum):
    open = "open"
    fixed = "fixed"
    reported = "reported"  # medium/low, listed in the PR


class AttributionKind(StrEnum):
    blame = "blame"  # line traced to a task commit
    checked_commit = "checked_commit"  # check failure tied to the DEV commit under check
    preexisting = "preexisting"  # line older than the task's base commit
    unknown = "unknown"


DETAIL_MAX = 4000
SNIPPET_MAX = 500


def _truncate(limit: int):
    def cut(v: str | None) -> str | None:
        return v if v is None or len(v) <= limit else v[:limit]

    return cut


def _stage1_steps() -> list[Step]:
    from .pipeline import STAGE1_STEPS

    return list(STAGE1_STEPS)


class Project(BaseModel):
    id: int | None = None
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    repo: str
    remote_url: str
    base_branch: str = "main"
    enabled_steps: list[Step] = Field(default_factory=_stage1_steps)
    protected_paths: list[str] = Field(default_factory=list)
    max_returns: int = 3
    notify_channel: str | None = None
    archived: bool = False
    sandbox_ro_paths: list[str] = Field(default_factory=list)  # extra read-only mounts for project tools
    secret_exceptions: list[str] = Field(default_factory=list)  # false positives of the secret scan

    @field_validator("enabled_steps")
    @classmethod
    def _check_steps(cls, v: list[Step]) -> list[Step]:
        from .pipeline import MANDATORY_STEPS, STEP_ORDER  # pipeline imports this module

        if len(set(v)) != len(v):
            raise ValueError("enabled_steps contains duplicates")
        missing = MANDATORY_STEPS - set(v)
        if missing:
            raise ValueError(f"missing mandatory steps: {sorted(missing)}")
        if v != [s for s in STEP_ORDER if s in v]:
            raise ValueError("enabled_steps must follow pipeline order")
        return v


class Check(BaseModel):
    id: int | None = None
    project_id: int
    position: int
    name: str
    command: str
    timeout_s: int = 600


class Agent(BaseModel):
    id: int | None = None
    project_id: int
    name: str
    role: Role
    cli: str = "claude"
    model: str
    prompt: str
    allowed_tools: list[str]
    disallowed_tools: list[str] = Field(default_factory=list)
    timeout_s: int = 1800
    active: bool = True


class AgentSnapshot(BaseModel):
    name: str
    role: Role
    cli: str
    model: str
    prompt: str
    allowed_tools: list[str]
    disallowed_tools: list[str]
    timeout_s: int

    @classmethod
    def from_agent(cls, agent: Agent) -> AgentSnapshot:
        return cls(**agent.model_dump(include=set(cls.model_fields)))


class Task(BaseModel):
    id: int | None = None
    project_id: int
    title: str
    description: str
    acceptance_criteria: list[str] = Field(min_length=1)
    state: TaskState = TaskState.QUEUED
    paused: bool = False
    returns: int = 0
    crashes: int = 0
    branch: str | None = None
    base_commit: str | None = None
    head_commit: str | None = None
    pr_url: str | None = None
    cost_usd: float = 0.0
    blocked_reason: str | None = None
    blocked_step: Step | None = None
    tainted: bool = False  # a secret is in the branch history; retry restarts from base
    # Not stored: the service fills them in while the task waits for a network, None otherwise.
    waiting_reason: str | None = None
    waiting_until: UtcDatetime | None = None  # the next attempt
    created_at: UtcDatetime = Field(default_factory=utcnow)
    updated_at: UtcDatetime = Field(default_factory=utcnow)


class Attempt(BaseModel):
    id: int | None = None
    task_id: int
    agent_id: int | None = None
    step: Step
    number: int
    status: AttemptStatus = AttemptStatus.running
    outcome: Outcome | None = None
    summary: str | None = None
    error: str | None = None  # step failure text; before schema 3 it was stored in summary
    cost_usd: float = 0.0
    started_at: UtcDatetime = Field(default_factory=utcnow)
    finished_at: UtcDatetime | None = None
    agent_snapshot: AgentSnapshot | None = None
    base_sha: str | None = None  # clone HEAD before the attempt
    commit_sha: str | None = None  # HEAD after its checkpoint; None for steps that commit nothing


class LogLine(BaseModel):
    attempt_id: int
    seq: int
    ts: UtcDatetime = Field(default_factory=utcnow)
    stream: LogStream
    text: str


class Attribution(BaseModel):
    """What attribution code returns for one finding."""

    kind: AttributionKind
    commit: str | None = None
    commit_subject: str | None = None
    attempt_id: int | None = None
    snippet: str | None = None
    origin_file: str | None = None  # the blamed commit's name of the file, when it was renamed since

    _cut_snippet = field_validator("snippet")(_truncate(SNIPPET_MAX))


class FindingBase(BaseModel):
    """Agent-facing finding shape; unknown keys (e.g. a forged `attribution`) are ignored."""

    severity: Severity
    file: str | None = None
    line: int | None = None
    scenario: str  # what goes wrong
    title: str
    detail: str | None = None  # raw error text, truncated to DETAIL_MAX
    category: str | None = None  # security findings only; "secret" is a leaked secret

    _cut_detail = field_validator("detail")(_truncate(DETAIL_MAX))


class FindingIn(FindingBase):
    attribution: Attribution | None = None  # filled by the executor


class Finding(FindingBase):
    id: int | None = None
    task_id: int
    attempt_id: int
    status: FindingStatus = FindingStatus.open
    attribution: Attribution = Field(default_factory=lambda: Attribution(kind=AttributionKind.unknown))


class ErrorReport(BaseModel):
    """One row of a task's error list, assembled by the DB layer."""

    finding_id: int
    severity: Severity
    title: str
    scenario: str
    detail: str | None = None
    file: str | None = None
    line: int | None = None
    snippet: str | None = None
    attribution: AttributionKind = AttributionKind.unknown
    introduced_commit: str | None = None
    commit_subject: str | None = None
    introduced_attempt_id: int | None = None
    introduced_step: Step | None = None
    introduced_attempt_number: int | None = None
    introduced_agent_name: str | None = None
    introduced_agent_role: Role | None = None
    introduced_agent_model: str | None = None
    attempt_id: int
    attempt_step: Step
    attempt_number: int
    attempt_agent_name: str | None = None
    status: FindingStatus
    task_id: int
    task_title: str
    category: str | None = None
    origin_file: str | None = None  # the file's name in introduced_commit, when it was renamed since


class AttemptDetail(Attempt):
    prompt: str | None = None  # None: not recorded
    input_findings: list[ErrorReport] = Field(default_factory=list)
    input_findings_omitted: int = 0  # given to the agent, but left out here to bound the reply


class CommitFile(BaseModel):
    path: str
    added: int | None = None  # None: binary file
    deleted: int | None = None


class CommitRecord(BaseModel):
    sha: str
    parent: str
    task_id: int
    attempt_id: int
    subject: str
    agent_name: str
    files: list[CommitFile] = Field(default_factory=list)
    files_omitted: int = 0  # changed too, but the list was too long
    created_at: UtcDatetime = Field(default_factory=utcnow)
    replaced: bool = False  # not stored: a later commit took its place, it is not in the task's branch any more


class CommitDetail(CommitRecord):
    diff: str
    diff_truncated: bool = False


class EventKind(StrEnum):
    text = "text"
    tool_use = "tool_use"
    tool_result = "tool_result"


class AttemptEventIn(BaseModel):
    """One agent action as parsed from the runner's stream."""

    kind: EventKind
    tool: str | None = None
    file: str | None = None  # repo-relative
    tool_use_id: str | None = None
    payload: str


class AttemptEvent(AttemptEventIn):
    attempt_id: int
    seq: int
    ts: UtcDatetime = Field(default_factory=utcnow)
    truncated: bool = False


class HistoryKind(StrEnum):
    commit = "commit"
    finding = "finding"
    crash = "crash"


class HistoryItem(BaseModel):
    kind: HistoryKind
    ref: str  # commit sha | finding id | attempt id
    ts: UtcDatetime
    project_id: int
    task_id: int
    task_title: str
    attempt_id: int
    step: Step
    agent_name: str | None = None  # who wrote the commit / introduced the finding (blame only) / crashed
    severity: Severity | None = None
    title: str
    file: str | None = None
    line: int | None = None
    security: bool = False  # found by the SECURITY step, or the finding has a category
    attribution: AttributionKind | None = None


class ErrorContext(BaseModel):
    """Everything that led to one finding."""

    error: ErrorReport
    found_by: AttemptDetail
    commit: CommitDetail | None = None
    introduced_by: AttemptDetail | None = None
    file_events: list[AttemptEvent] = Field(default_factory=list)  # of introduced_by, touching error.file; capped
    events_recorded: bool = False  # False: purged or never recorded
    events_incomplete: bool = False  # the recording stopped at its limit, or some lines could not be parsed


class ServiceStatus(BaseModel):
    pid: int
    version: str
    protocol: int
    started_at: UtcDatetime
    running_task_id: int | None = None
    running_attempt_id: int | None = None
    problems: list[str] = Field(default_factory=list)
    missing_tokens: list[str] = Field(default_factory=list)  # variable names, never values
    env_path: str


class OutboxMessage(BaseModel):
    id: int | None = None
    task_id: int | None = None
    event: str
    text: str
    created_at: UtcDatetime = Field(default_factory=utcnow)
    sent_at: UtcDatetime | None = None


class StepResult(BaseModel):
    outcome: Outcome
    summary: str = ""
    findings: list[FindingIn] = Field(default_factory=list)
    cost_usd: float = 0.0
    head_commit: str | None = None
    pr_url: str | None = None
    error: str | None = None
    commit: CommitDetail | None = None  # DEV only: stored together with the attempt
    block_reason: str | None = None  # set: the task goes to BLOCKED at once
    blocked_step: Step | None = None  # with block_reason: where a retry goes on, if not at DEV
    offline: bool = False  # a crash for want of a network: tried again later, not counted


class Transition(BaseModel):
    new_state: TaskState
    returns: int
    crashes: int
    blocked_reason: str | None = None
    blocked_step: Step | None = None
    events: list[str] = Field(default_factory=list)  # subset of pr_ready, blocked, critical_finding
