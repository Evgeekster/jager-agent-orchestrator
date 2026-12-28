"""Concrete step executors: DEV, CHECKS, REVIEW, SECURITY, PUBLISH. They return StepResult; the engine finishes the attempt."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from pathlib import Path

from agent_orchestrator.checks import run_checks
from agent_orchestrator.db import Database
from agent_orchestrator.db.history import DIFF_MAX_BYTES, cut_utf8
from agent_orchestrator.engine import StepContext
from agent_orchestrator.models import (
    AgentSnapshot,
    Attribution,
    AttributionKind,
    CommitDetail,
    Finding,
    FindingBase,
    FindingIn,
    FindingStatus,
    Outcome,
    Project,
    Severity,
    Step,
    StepResult,
    Task,
)
from agent_orchestrator.publish import publish
from agent_orchestrator.review.findings import ReviewParseError, parse_findings, review_outcome
from agent_orchestrator.review.prompts import FINDINGS_SCHEMA, build_dev_prompt, build_review_prompt, dev_findings
from agent_orchestrator.runner.base import AgentRunner, RunRequest, RunResult
from agent_orchestrator.security.prompt import CATEGORIES, SECRET, SECURITY_SCHEMA, build_security_prompt, system_prompt
from agent_orchestrator.security.secrets import SecretHit, path_excepted
from agent_orchestrator.workspace.git import GitError
from agent_orchestrator.workspace.githost import GitHost
from agent_orchestrator.workspace.workspace import SecretsFound, TreeRefused, Workspace
from agent_orchestrator.workspace.worktree import relative_path

NO_GITHUB_TOKEN = "нет токена GitHub"
SECRETS_MAX = 20
LINE_MAX = 2**31 - 1
CLAUDE_API = ("api.anthropic.com", 443)
PROBE_TIMEOUT_S = 5.0
_NO_CONNECTION = re.compile(r"unable to connect|connection error|fetch failed|ENOTFOUND|ECONN|ETIMEDOUT|EAI_AGAIN|ENETUNREACH", re.IGNORECASE)
Ready = Callable[[Project], str | None]  # why the task's result could not be published, or None


def _crash(error: str, cost: float = 0.0) -> StepResult:
    return StepResult(outcome=Outcome.crash, error=error, cost_usd=cost)


def _run_error(res: RunResult) -> str | None:
    if res.timed_out:
        return res.error or "агент превысил таймаут"
    return res.error


async def claude_reachable() -> bool:
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_S):
            _, writer = await asyncio.open_connection(*CLAUDE_API)
        writer.close()
        return True
    except (OSError, TimeoutError):
        return False


async def _agent_crash(error: str, cost: float) -> StepResult:
    """A lost network is not the task's fault. The agent's word alone does not count: such an attempt is free."""
    offline = cost == 0 and _NO_CONNECTION.search(error) is not None and not await claude_reachable()
    if offline:
        error = f"нет связи с {CLAUDE_API[0]}: {error}"
    return StepResult(outcome=Outcome.crash, error=error, cost_usd=cost, offline=offline)


class _TooBig(Exception):
    """Nobody may take a change that was not shown for a reviewed one."""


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
    def __init__(self, db: Database, workspace: Workspace, ready: Ready = lambda project: None) -> None:
        self.db = db
        self.workspace = workspace
        self._ready = ready

    def _not_ready(self, ctx: StepContext) -> StepResult | None:
        """Before anything is paid for: a missing token would only show up at the end."""
        if (problem := self._ready(ctx.project)) is None:
            return None
        return StepResult(outcome=Outcome.crash, error=problem, block_reason=problem, blocked_step=ctx.attempt.step)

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
    def __init__(self, db: Database, workspace: Workspace, runner: AgentRunner, ready: Ready = lambda project: None) -> None:
        super().__init__(db, workspace, ready)
        self.runner = runner

    async def execute(self, ctx: StepContext) -> StepResult:
        snapshot = ctx.attempt.agent_snapshot
        if snapshot is None:
            return _crash("у попытки DEV нет настроек агента")
        if (stop := self._not_ready(ctx)) is not None:
            return stop
        task = await self._prepare(ctx)
        base = await self._reset_to_head(ctx, task)
        self.db.set_attempt_commits(ctx.attempt.id, base, None)  # type: ignore[arg-type]
        to_fix = [f.id for f in dev_findings(ctx.findings) if f.id is not None]
        request = RunRequest(
            snapshot=snapshot,
            prompt=build_dev_prompt(task, ctx.findings, await self.workspace.guidance(ctx.project, task)),
            cwd=self.workspace.clone_path(ctx.project, task),
            ro_paths=_tool_paths(ctx),
        )
        await asyncio.to_thread(ctx.record_prompt, request.prompt, to_fix)
        res = await self.runner.run(request, ctx.log, ctx.record_event)
        if (error := _run_error(res)) is not None:
            return await _agent_crash(error, res.cost_usd)
        try:
            commit = await self.workspace.checkpoint(ctx.project, task, ctx.attempt, snapshot, base)
            record = await self._record(ctx, task, base, commit) if commit != base else None  # may fail: before any change
        except SecretsFound as e:
            return StepResult(
                outcome=Outcome.crash, error=str(e), cost_usd=res.cost_usd, findings=_secret_findings(e.hits)
            )
        except TreeRefused as e:
            told = FindingIn(severity=Severity.high, title="изменения не приняты, коммит не создан", scenario=str(e))
            return StepResult(outcome=Outcome.crash, error=str(e), cost_usd=res.cost_usd, findings=[told])
        except GitError as e:  # the agent has been paid for all the same
            return _crash(str(e), res.cost_usd)
        self.db.set_attempt_commits(ctx.attempt.id, base, commit)  # type: ignore[arg-type]
        self.db.set_findings_status(to_fix, FindingStatus.fixed)
        return StepResult(
            outcome=Outcome.ok, summary=res.result_text[:500], cost_usd=res.cost_usd, head_commit=commit, commit=record
        )

    async def _record(self, ctx: StepContext, task: Task, parent: str, sha: str) -> CommitDetail:
        """The commit as the history keeps it."""
        diff = await self.workspace.commit_diff(ctx.project, task, parent, sha)
        # cut here, or everything on the way to the database would redact all of it again
        diff, cut = await asyncio.to_thread(lambda: cut_utf8(self.workspace.redactor.redact(diff), DIFF_MAX_BYTES))
        return CommitDetail(
            sha=sha, parent=parent, task_id=task.id, attempt_id=ctx.attempt.id,  # type: ignore[arg-type]
            subject=await self.workspace.commit_subject(ctx.project, task, sha),
            agent_name=ctx.attempt.agent_snapshot.name,  # type: ignore[union-attr]
            files=await self.workspace.commit_files(ctx.project, task, parent, sha), diff=diff, diff_truncated=cut,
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
    """A read-only agent judges the diff of the task's head commit and answers with findings."""

    step = Step.REVIEW
    schema = FINDINGS_SCHEMA

    def __init__(self, db: Database, workspace: Workspace, runner: AgentRunner, ready: Ready = lambda project: None) -> None:
        super().__init__(db, workspace, ready)
        self.runner = runner

    def _snapshot(self, ctx: StepContext, snapshot: AgentSnapshot) -> AgentSnapshot:
        return snapshot

    async def _diffs(self, ctx: StepContext, task: Task, *ranges: tuple[str, str]) -> list[str]:
        """What a reviewer reads: not redacted, or an agent could hide code behind something that looks secret."""
        limit = self.workspace.config.review_max_bytes
        diffs = [await self.workspace.rendered_diff(ctx.project, task, old, new, limit) for old, new in ranges]
        if (size := sum(d.size for d in diffs)) > limit:
            files = ", ".join(f"{name} ({n // 1024} КБ)" for name, n in max(diffs, key=lambda d: d.size).largest[:3])
            raise _TooBig(
                f"изменение слишком велико для проверки: {size // 1024} КБ, предел {limit // 1024} КБ; больше всего: {files}. "
                "Оно никем не проверено. Разбейте задачу на части или увеличьте review_max_bytes в config.toml, "
                "перезапустите сервис и повторите задачу"
            )
        return [d.text for d in diffs]

    async def _prompt(self, ctx: StepContext, task: Task, reviewed: str) -> str:
        [diff] = await self._diffs(ctx, task, (task.base_commit, reviewed))  # type: ignore[arg-type]
        return build_review_prompt(task, diff, str(self.workspace.clone_path(ctx.project, task)))

    async def _judge(self, ctx: StepContext, task: Task, reviewed: str, findings: list[FindingIn]) -> str | None:
        """May change the findings; returns a reason to block the task."""
        return None

    def _told(self, request: RunRequest) -> str:
        """What the history keeps as the prompt; the agent's own settings are in the attempt already."""
        return request.prompt

    def _parse(self, res: RunResult) -> list[FindingIn]:
        findings = parse_findings(res)
        for f in findings:
            f.category = None  # only SECURITY has categories; the schema does not offer them here
        return findings

    async def execute(self, ctx: StepContext) -> StepResult:
        snapshot = ctx.attempt.agent_snapshot
        if snapshot is None:
            return _crash(f"у попытки {self.step.value} нет настроек агента")
        if (stop := self._not_ready(ctx)) is not None:
            return stop
        task = await self._prepare(ctx)
        reviewed = await self._reset_to_head(ctx, task)  # the sha the reviewer sees; blame targets it
        self.db.set_attempt_commits(ctx.attempt.id, reviewed, None)  # type: ignore[arg-type]
        try:
            prompt = await self._prompt(ctx, task, reviewed)
        except _TooBig as e:
            return StepResult(outcome=Outcome.crash, error=str(e), block_reason=str(e), blocked_step=self.step)
        request = RunRequest(
            snapshot=self._snapshot(ctx, snapshot),
            prompt=prompt,
            cwd=self.workspace.clone_path(ctx.project, task),
            ro_paths=_tool_paths(ctx),
            json_schema=self.schema,
        )
        await asyncio.to_thread(ctx.record_prompt, self._told(request), [])  # no earlier findings are shown to it
        res = await self.runner.run(request, ctx.log, ctx.record_event)
        if (error := _run_error(res)) is not None:
            return await _agent_crash(error, res.cost_usd)
        try:
            findings = self._parse(res)
        except ReviewParseError as e:
            return _crash(f"агент шага {self.step.value} вернул непонятный ответ: {e}", res.cost_usd)
        _normalise(request.cwd, findings)
        attempts = self._attempt_commits(task)
        for f in findings:  # before any later DEV round changes the clone
            f.attribution = await self._attribute(ctx, task, f, reviewed, attempts)
        reason = await self._judge(ctx, task, reviewed, findings)
        outcome = review_outcome(findings)
        summary = f"замечаний: {len(findings)}" if findings else "замечаний нет"
        return StepResult(outcome=outcome, summary=summary, findings=findings, cost_usd=res.cost_usd,
                          block_reason=reason)

    async def _attribute(
        self, ctx: StepContext, task: Task, f: FindingIn, reviewed: str, attempts: dict[str, int]
    ) -> Attribution:
        if not f.file or not f.line:
            return Attribution(kind=AttributionKind.unknown)
        return await self.workspace.blame(ctx.project, task, reviewed, f.file, f.line, attempts)


def _leak_reason(places: str = "") -> str:
    return (f"в коммите задачи найден секрет{places}: отзовите его. Ветка не опубликована, повтор начнёт её заново. "
            "Если это не настоящий секрет, добавьте файл в исключения проекта (secret_exceptions)")


def _tainted() -> StepResult:
    """Another DEV round cannot help: the secret stays in the branch history."""
    return StepResult(outcome=Outcome.fail, summary="найден секрет", block_reason=_leak_reason())


class SecurityExecutor(ReviewExecutor):
    """The mandatory security review. It does not see what the ordinary reviewer found (ctx.findings)."""

    step = Step.SECURITY
    schema = SECURITY_SCHEMA

    def _snapshot(self, ctx: StepContext, snapshot: AgentSnapshot) -> AgentSnapshot:
        return snapshot.model_copy(update={"prompt": system_prompt(snapshot.prompt, ctx.project.secret_exceptions)})

    def _told(self, request: RunRequest) -> str:
        return f"[системный промпт]\n{request.snapshot.prompt}\n\n[промпт]\n{request.prompt}"

    async def _prompt(self, ctx: StepContext, task: Task, reviewed: str) -> str:
        [diff] = await self._diffs(ctx, task, (task.base_commit, reviewed))  # type: ignore[arg-type]
        commits = await self.workspace.branch_commits(ctx.project, task, reviewed)
        each = await self._diffs(ctx, task, *commits) if len(commits) > 1 else []
        return build_security_prompt(task, diff, str(self.workspace.clone_path(ctx.project, task)),
                                     [(sha, text) for (_, sha), text in zip(commits, each)])

    def _parse(self, res: RunResult) -> list[FindingIn]:
        findings = parse_findings(res)
        for i, f in enumerate(findings):
            if f.category not in CATEGORIES:  # the value itself is not quoted: nobody knows what it is
                raise ReviewParseError(f"у замечания {i} нет известной категории (category)")
            if f.category == SECRET:
                f.severity = Severity.critical
        return findings

    async def execute(self, ctx: StepContext) -> StepResult:
        if ctx.task.tainted:  # the service died after marking the task: the verdict stands
            return _tainted()
        return await super().execute(ctx)

    async def _judge(self, ctx: StepContext, task: Task, reviewed: str, findings: list[FindingIn]) -> str | None:
        leaks = [f for f in findings if f.category == SECRET and not await self._known_sample(ctx, task, reviewed, f)]
        if not leaks:
            return None
        self.db.update_task(task.id, tainted=True)  # type: ignore[arg-type]  # first: PUBLISH refuses such a task
        for f in leaks:
            await self._forget(ctx, task, reviewed, f)
        places = {(f.file, f.line) for f in leaks}
        for f in findings:  # another finding may quote the same line
            if (f.file, f.line) in places and f.attribution is not None and f.attribution.snippet:
                f.attribution.snippet = "***"
        where = ", ".join(f"{f.file}:{f.line}" if f.line else f.file for f in leaks[:5] if f.file)
        return _leak_reason(f" ({where})" if where else "")

    async def _known_sample(self, ctx: StepContext, task: Task, reviewed: str, f: FindingIn) -> bool:
        """Declared an exception by the owner, or in a file older than the task and untouched by it: another branch would not help. It stays a
        finding, but does not stop the task. One of the service's own tokens is a leak wherever it is."""
        if f.file is None:
            return False
        if path_excepted(f.file, ctx.project.secret_exceptions):
            why = "файл в исключениях проекта"
        elif (  # the old line alone proves nothing: an earlier commit of the branch may have held the secret there
            f.attribution is not None and f.attribution.kind == AttributionKind.preexisting
            and not await self.workspace.branch_touches(ctx.project, task, reviewed, f.file)
        ):
            why = "строка была в проекте до задачи"
        else:
            return False
        if await self.workspace.holds_own_token(ctx.project, task, reviewed, f.file):
            return False
        f.severity, f.scenario = Severity.medium, f"[{why}, задача не остановлена] {f.scenario}"
        return True

    async def _forget(self, ctx: StepContext, task: Task, reviewed: str, f: FindingIn) -> None:
        """No pattern knows this secret, so what the database keeps of it has to be masked by hand."""
        if not f.file or not f.line:
            return
        commits = await self.workspace.branch_commits(ctx.project, task, reviewed)
        for _, sha in commits:  # the line may be meant in any of them
            if line := await self.workspace.raw_line(ctx.project, task, sha, f.file, f.line):
                await asyncio.to_thread(self.db.hide_line, task.id, line)


def _as_in(f: Finding) -> FindingIn:
    return FindingIn(**f.model_dump(include=set(FindingBase.model_fields)))


class PublishExecutor(_Base):
    def __init__(
        self, db: Database, workspace: Workspace, githost_factory: Callable[[], GitHost | None],
        ready: Ready = lambda project: None,
    ) -> None:
        super().__init__(db, workspace, ready)
        self._githost_factory = githost_factory

    async def execute(self, ctx: StepContext) -> StepResult:
        if ctx.task.tainted:
            return _tainted()
        if (stop := self._not_ready(ctx)) is not None:
            return stop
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
    "ChecksExecutor", "DevExecutor", "NO_GITHUB_TOKEN", "PublishExecutor", "ReviewExecutor", "SecurityExecutor",
]
