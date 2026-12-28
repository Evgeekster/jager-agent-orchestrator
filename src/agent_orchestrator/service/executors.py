"""Concrete step executors: DEV, CHECKS, REVIEW, PUBLISH. They return StepResult; the engine finishes the attempt."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from agent_orchestrator.checks import run_checks
from agent_orchestrator.db import Database
from agent_orchestrator.engine import StepContext
from agent_orchestrator.models import (
    Attribution,
    AttributionKind,
    Finding,
    FindingBase,
    FindingIn,
    FindingStatus,
    Outcome,
    Severity,
    Step,
    StepResult,
    Task,
)
from agent_orchestrator.publish import publish
from agent_orchestrator.review.findings import ReviewParseError, parse_findings, review_outcome
from agent_orchestrator.review.prompts import FINDINGS_SCHEMA, build_dev_prompt, build_review_prompt
from agent_orchestrator.runner.base import AgentRunner, RunRequest, RunResult
from agent_orchestrator.security.secrets import SecretHit
from agent_orchestrator.workspace.githost import GitHost
from agent_orchestrator.workspace.workspace import SecretsFound, Workspace
from agent_orchestrator.workspace.worktree import relative_path

NO_GITHUB_TOKEN = "нет токена GitHub"
SECRET = "secret"  # FindingBase.category of a leaked secret
SECRETS_MAX = 20
LINE_MAX = 2**31 - 1


def _crash(error: str, cost: float = 0.0) -> StepResult:
    return StepResult(outcome=Outcome.crash, error=error, cost_usd=cost)


def _run_error(res: RunResult) -> str | None:
    if res.timed_out:
        return res.error or "агент превысил таймаут"
    return res.error


def _secret_findings(hits: list[SecretHit]) -> list[FindingIn]:
    """Found before the commit: they tell the next DEV attempt what to remove. Never the value."""
    shown = [FindingIn(
        severity=Severity.critical, category=SECRET, title=f"секрет в изменениях: {h.kind}", file=h.file,
        line=h.line or None, scenario="значение попало бы в историю ветки и в публичный PR; коммит не создан",
    ) for h in hits[:SECRETS_MAX]]
    if (more := len(hits) - SECRETS_MAX) > 0:
        shown.append(FindingIn(severity=Severity.critical, category=SECRET, title=f"секреты в изменениях: ещё {more}",
                               scenario="значения попали бы в историю ветки и в публичный PR; коммит не создан"))
    return shown


def _normalise(clone: Path, findings: list[FindingIn]) -> None:
    """Agents may name files by the clone's absolute path and lines that do not fit the database."""
    for f in findings:
        f.file = relative_path(clone, f.file)
        if f.file is None or f.line is None or not 1 <= f.line <= LINE_MAX:
            f.line = None


def _tool_paths(ctx: StepContext) -> list[Path]:
    return [Path(p) for p in ctx.project.sandbox_ro_paths]


class _Base:
    def __init__(self, db: Database, workspace: Workspace) -> None:
        self.db = db
        self.workspace = workspace

    async def _prepare(self, ctx: StepContext) -> Task:
        """Make sure the clone exists and the task knows its branch and base commit."""
        info = await self.workspace.prepare_clone(ctx.project, ctx.task)
        updates: dict = {}
        if ctx.task.base_commit is None:  # set once; afterwards the DB value is the only truth
            updates["base_commit"] = info.base_commit
        if ctx.task.branch != info.branch:
            updates["branch"] = info.branch
        return self.db.update_task(ctx.task.id, **updates) if updates else ctx.task  # type: ignore[arg-type]

    async def _reset_to_head(self, ctx: StepContext, task: Task) -> str:
        """Put the clone exactly on the task's head (or base) commit; returns that sha."""
        target = task.head_commit or task.base_commit
        await self.workspace.reset_to(ctx.project, task, target)  # type: ignore[arg-type]
        return await self.workspace.head(ctx.project, task)

    def _attempt_commits(self, task: Task) -> dict[str, int]:
        """sha -> id of the DEV attempt that created it (a DEV round that changed nothing does not count)."""
        return {
            a.commit_sha: a.id  # type: ignore[misc]
            for a in self.db.list_attempts(task.id)  # type: ignore[arg-type]
            if a.step == Step.DEV and a.commit_sha and a.commit_sha != a.base_sha and a.id is not None
        }


class DevExecutor(_Base):
    def __init__(self, db: Database, workspace: Workspace, runner: AgentRunner) -> None:
        super().__init__(db, workspace)
        self.runner = runner

    async def execute(self, ctx: StepContext) -> StepResult:
        snapshot = ctx.attempt.agent_snapshot
        if snapshot is None:
            return _crash("у попытки DEV нет настроек агента")
        task = await self._prepare(ctx)
        base = await self._reset_to_head(ctx, task)
        self.db.set_attempt_commits(ctx.attempt.id, base, None)  # type: ignore[arg-type]
        request = RunRequest(
            snapshot=snapshot,
            prompt=build_dev_prompt(task, ctx.findings),
            cwd=self.workspace.clone_path(ctx.project, task),
            ro_paths=_tool_paths(ctx),
        )
        res = await self.runner.run(request, ctx.log)
        if (error := _run_error(res)) is not None:
            return _crash(error, res.cost_usd)
        try:
            commit = await self.workspace.checkpoint(ctx.project, task, ctx.attempt, snapshot, base)
        except SecretsFound as e:
            return StepResult(
                outcome=Outcome.crash, error=str(e), cost_usd=res.cost_usd, findings=_secret_findings(e.hits)
            )
        self.db.set_attempt_commits(ctx.attempt.id, base, commit)  # type: ignore[arg-type]
        fixed = [f.id for f in ctx.findings if f.severity.blocking and f.id is not None]
        self.db.set_findings_status(fixed, FindingStatus.fixed)
        return StepResult(
            outcome=Outcome.ok, summary=res.result_text[:500], cost_usd=res.cost_usd, head_commit=commit
        )


class ChecksExecutor(_Base):
    async def execute(self, ctx: StepContext) -> StepResult:
        task = await self._prepare(ctx)
        head = await self._reset_to_head(ctx, task)
        self.db.set_attempt_commits(ctx.attempt.id, head, None)  # type: ignore[arg-type]
        result = await run_checks(self.workspace, ctx.project, task, ctx.checks, ctx.log, head)
        if result.findings:
            attempts = self._attempt_commits(task)
            subject = await self.workspace.commit_subject(ctx.project, task, head)
            for f in result.findings:
                f.attribution = await self._attribute(ctx, task, f, head, subject, attempts)
        return result

    async def _attribute(
        self, ctx: StepContext, task: Task, f: FindingIn, head: str, subject: str, attempts: dict[str, int]
    ) -> Attribution:
        if head == task.base_commit:  # no agent commit under check: nobody to blame
            return Attribution(kind=AttributionKind.unknown)
        fallback = Attribution(
            kind=AttributionKind.checked_commit, commit=head, commit_subject=subject, attempt_id=attempts.get(head)
        )
        if f.file and f.line:
            blamed = await self.workspace.blame(ctx.project, task, head, f.file, f.line, attempts)
            if blamed.kind == AttributionKind.blame:
                return blamed
            if blamed.snippet:  # keep the line text even when the line predates the commit
                fallback.snippet = blamed.snippet
        return fallback


class ReviewExecutor(_Base):
    def __init__(self, db: Database, workspace: Workspace, runner: AgentRunner) -> None:
        super().__init__(db, workspace)
        self.runner = runner

    async def execute(self, ctx: StepContext) -> StepResult:
        snapshot = ctx.attempt.agent_snapshot
        if snapshot is None:
            return _crash("у попытки REVIEW нет настроек агента")
        task = await self._prepare(ctx)
        reviewed = await self._reset_to_head(ctx, task)  # the sha the reviewer sees; blame targets it
        self.db.set_attempt_commits(ctx.attempt.id, reviewed, None)  # type: ignore[arg-type]
        diff = await self.workspace.diff(ctx.project, task, reviewed)
        request = RunRequest(
            snapshot=snapshot,
            prompt=build_review_prompt(task, diff),
            cwd=self.workspace.clone_path(ctx.project, task),
            ro_paths=_tool_paths(ctx),
            json_schema=FINDINGS_SCHEMA,
        )
        res = await self.runner.run(request, ctx.log)
        if (error := _run_error(res)) is not None:
            return _crash(error, res.cost_usd)
        try:
            findings = parse_findings(res)
        except ReviewParseError as e:
            return _crash(f"ревьюер вернул непонятный ответ: {e}", res.cost_usd)
        _normalise(request.cwd, findings)
        attempts = self._attempt_commits(task)
        for f in findings:  # before any later DEV round changes the clone
            f.attribution = await self._attribute(ctx, task, f, reviewed, attempts)
        outcome = review_outcome(findings)
        summary = f"замечаний: {len(findings)}" if findings else "замечаний нет"
        return StepResult(outcome=outcome, summary=summary, findings=findings, cost_usd=res.cost_usd)

    async def _attribute(
        self, ctx: StepContext, task: Task, f: FindingIn, reviewed: str, attempts: dict[str, int]
    ) -> Attribution:
        if not f.file or not f.line:
            return Attribution(kind=AttributionKind.unknown)
        return await self.workspace.blame(ctx.project, task, reviewed, f.file, f.line, attempts)


def _as_in(f: Finding) -> FindingIn:
    return FindingIn(**f.model_dump(include=set(FindingBase.model_fields)))


class PublishExecutor(_Base):
    def __init__(self, db: Database, workspace: Workspace, githost_factory: Callable[[], GitHost | None]) -> None:
        super().__init__(db, workspace)
        self._githost_factory = githost_factory

    async def execute(self, ctx: StepContext) -> StepResult:
        githost = self._githost_factory()
        if githost is None:
            return _crash(NO_GITHUB_TOKEN)
        task = ctx.task
        if task.head_commit:  # what is published is the reviewed head from the DB, not the clone's HEAD
            self.db.set_attempt_commits(ctx.attempt.id, task.head_commit, None)  # type: ignore[arg-type]
        minor = [f for f in ctx.findings if not f.severity.blocking]
        result = await publish(self.workspace, githost, ctx.project, task, [_as_in(f) for f in minor])
        if result.outcome == Outcome.ok:
            self.db.set_findings_status([f.id for f in minor if f.id is not None], FindingStatus.reported)
        return result


__all__ = [
    "ChecksExecutor", "DevExecutor", "NO_GITHUB_TOKEN", "PublishExecutor", "ReviewExecutor",
]
