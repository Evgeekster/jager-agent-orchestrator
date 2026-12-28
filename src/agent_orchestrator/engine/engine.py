"""The step loop: picks the next step from the transition table, runs it, survives stop and crash."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial

from agent_orchestrator.api.protocol import ATTEMPT_CHANGED, LOG, TASK_CHANGED, ApiError
from agent_orchestrator.db import Database
from agent_orchestrator.history import service_note
from agent_orchestrator.models import (
    Attempt,
    AttemptStatus,
    FindingStatus,
    LogStream,
    Outcome,
    Role,
    Step,
    StepResult,
    Task,
    TaskState,
    Transition,
    decide,
    first_step,
    retry_blocked,
    utcnow,
)

from agent_orchestrator.security.redact import Redactor

from .events import EventBus
from .executors import StepContext, StepExecutor
from .recorder import EventRecorder

log = logging.getLogger(__name__)

AGENTLESS_TIMEOUT_S = 2700  # more than all checks together may take (checks.runner.BUDGET_S) and the git around them
RECOVER_TIMEOUT_S = 60.0  # for each task: every step puts its clone in order anyway
# The runner enforces the agent's own timeout and reports it (with the cost so far); the engine's
# step timeout is only a backstop, so it must fire later.
AGENT_TIMEOUT_MARGIN_S = 60.0
OFFLINE_DELAYS_S = (30, 60, 120, 300, 600)  # the last one repeats
REASON_ERROR_MAX = 500
ROLE_FOR_STEP: dict[Step, Role | None] = {
    Step.DEV: Role.dev,
    Step.REVIEW: Role.reviewer,
    Step.TESTS: Role.tester,
    Step.SECURITY: Role.security,
    Step.QA: Role.qa,
    Step.CHECKS: None,
    Step.PUBLISH: None,
}


def role_for(step: Step) -> Role | None:
    return ROLE_FOR_STEP[step]


def short_error(error: str) -> str:
    error = " ".join(error.split())
    return error[:REASON_ERROR_MAX] + ("…" if len(error) > REASON_ERROR_MAX else "")


def _tell_why(transition: Transition, result: StepResult) -> None:
    if transition.new_state == TaskState.BLOCKED and result.outcome != Outcome.fail and result.error:
        transition.blocked_reason = f"{transition.blocked_reason}: {short_error(result.error)}"


@dataclass
class _Waiting:
    """For a network."""

    not_before: float  # by the monotonic clock
    tries: int
    until: datetime
    reason: str


@dataclass
class _Running:
    task_id: int
    attempt_id: int
    work: asyncio.Task[StepResult]
    stopped: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event)


class Engine:
    def __init__(
        self,
        db: Database,
        executors: dict[Step, StepExecutor],
        bus: EventBus,
        *,
        poll_interval: float = 1.0,
        agentless_timeout_s: float = AGENTLESS_TIMEOUT_S,
        agent_timeout_margin_s: float = AGENT_TIMEOUT_MARGIN_S,
        redactor: Redactor | None = None,
        on_recover: Callable[[Task], Awaitable[None] | None] | None = None,
    ) -> None:
        self.db = db
        self.executors = executors
        self.bus = bus
        self.poll_interval = poll_interval
        self.agentless_timeout_s = agentless_timeout_s
        self.agent_timeout_margin_s = agent_timeout_margin_s
        self.on_recover = on_recover
        self.redactor = redactor or Redactor([])
        self._lock = asyncio.Lock()  # one step at a time
        self._running: _Running | None = None
        self._waiting: dict[int, _Waiting] = {}  # by task id
        self.recover_timeout_s = RECOVER_TIMEOUT_S

    @property
    def running(self) -> tuple[int, int] | None:
        """(task id, attempt id) of the step being executed."""
        return (self._running.task_id, self._running.attempt_id) if self._running else None

    def with_waiting(self, task: Task) -> Task:
        """The task as clients see it."""
        waiting = self._waiting.get(task.id)  # type: ignore[arg-type]
        if waiting is None or waiting.not_before <= time.monotonic() or self.running and self.running[0] == task.id:
            return task
        return task.model_copy(update={"waiting_reason": waiting.reason, "waiting_until": waiting.until})

    # ---- loop ----

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                now = time.monotonic()
                task = self.db.next_runnable_task([i for i, w in self._waiting.items() if w.not_before > now])
                if task is not None:
                    await self.run_one_step(task)
                    continue
            except Exception:
                log.exception("engine step failed")
            try:
                await asyncio.wait_for(stop_event.wait(), self.poll_interval)
            except TimeoutError:
                pass

    async def run_one_step(self, task: Task) -> Task:
        async with self._lock:
            task = self.db.get_task(task.id) or task  # type: ignore[arg-type]
            if task.state in (TaskState.HUMAN, TaskState.BLOCKED):
                raise ApiError("invalid_state", f"task {task.id} is {task.state}, nothing to run")
            project = self.db.get_project(task.project_id)
            if project is None:
                raise ApiError("not_found", f"project {task.project_id} not found")
            if task.state == TaskState.QUEUED:
                task = self.db.update_task(task.id, state=first_step(project.enabled_steps))
                self._publish_task(task)
                return task
            return await self._run_step(task, project)

    # ---- one step ----

    async def _run_step(self, task: Task, project) -> Task:
        step = Step(task.state.value)
        role = role_for(step)
        agent = self.db.active_agent(project.id, role) if role else None
        attempt = self.db.start_attempt(task.id, step, agent)
        try:
            return await self._run_attempt(task, project, step, role, agent, attempt)
        except Exception:
            log.exception("step %s of task %s failed outside the executor", step, task.id)
            closed = self._close_failed(task.id, project, attempt, f"внутренний сбой движка в шаге {step.value}")
            if closed is None:
                raise
            return closed

    def _close_failed(self, task_id: int, project, attempt: Attempt, error: str) -> Task | None:
        """Never leave an attempt `running`: finish it as a crash, else interrupt it.

        Returns the updated task if the crash was committed, None otherwise (caller re-raises).
        """
        try:
            current = self.db.get_attempt(attempt.id)
            if current is None or current.status != AttemptStatus.running:
                return None
            task = self.db.get_task(task_id)
            result = StepResult(outcome=Outcome.crash, error=error)
            transition = decide(
                task, Step(task.state.value), result.outcome, project.enabled_steps, project.max_returns
            )
            _tell_why(transition, result)
            return self.db.finish_step(attempt.id, result, transition, {})
        except Exception:
            log.exception("could not finish attempt %s as a crash; interrupting it", attempt.id)
            try:
                self.db.interrupt_attempt(attempt.id)
            except Exception:
                log.exception("could not interrupt attempt %s", attempt.id)
            return None

    async def _run_attempt(
        self, task: Task, project, step: Step, role: Role | None, agent, attempt: Attempt
    ) -> Task:
        self._publish_attempt(attempt)

        hide = {stream: self.redactor.line_filter() for stream in LogStream}

        async def on_line(stream: LogStream, text: str) -> None:
            text = hide[stream](text).encode("utf-8", "replace").decode("utf-8")  # lone surrogates cannot be stored
            line = self.db.append_log(attempt.id, stream, text)
            if line is not None:
                self.bus.publish(LOG, line)

        if role is not None and agent is None:
            error = f"нет активного агента роли {role.value}"
            await on_line(LogStream.system, error)
            reason = f"{error}: добавьте его в проект и повторите задачу"  # trying again by itself cannot help
            result = StepResult(outcome=Outcome.crash, error=error, block_reason=reason)
            result.blocked_step = step
            return self._finish(task, project, attempt, result)

        recorder = EventRecorder(self.db, attempt.id)
        ctx = StepContext(
            project=project,
            task=task,
            attempt=attempt,
            checks=self.db.list_checks(project.id),
            agent=agent,
            findings=self.db.list_findings(task.id, FindingStatus.open),
            log=on_line,
            record_event=recorder.add,
            record_prompt=partial(self.db.record_prompt, attempt.id),
        )
        timeout = float(agent.timeout_s) + self.agent_timeout_margin_s if agent else self.agentless_timeout_s
        running = _Running(task.id, attempt.id, asyncio.ensure_future(self._execute(step, ctx, timeout)))
        self._running = running
        if task.id in self._waiting:
            self._publish_task(task)
        try:
            try:
                result = await running.work
            except asyncio.CancelledError:
                cancelled = await recorder.close()  # the actions first: the attempt is over once it is interrupted
                if cancelled or not running.stopped:  # the engine itself is being cancelled (shutdown)
                    running.work.cancel()
                    self.db.interrupt_attempt(attempt.id)
                    raise
                self.db.interrupt_attempt(attempt.id)
                self._publish_attempt(self.db.get_attempt(attempt.id))
                task = self.db.get_task(task.id)
                self._publish_task(task)
                return task
            cancelled = await recorder.close()
            if result.offline and result.block_reason is None:
                tries = waiting.tries if (waiting := self._waiting.get(task.id)) else 0
                delay = OFFLINE_DELAYS_S[min(tries, len(OFFLINE_DELAYS_S) - 1)]
                reason = short_error(self.redactor.redact(result.error or "нет сети"))
                self._waiting[task.id] = _Waiting(
                    time.monotonic() + delay, tries + 1, utcnow() + timedelta(seconds=delay), reason)
                if not tries:
                    self.db.enqueue(task.id, "waiting", f"Задача #{task.id} ждёт сеть, попытки повторяются сами: {reason}")
                result.error = f"{result.error}. Попытка не считается, следующая через {delay} с"
                await on_line(LogStream.system, result.error)
            else:
                self._waiting.pop(task.id, None)
            task = self._finish(task, project, attempt, result)
            if cancelled:  # only now: the executor has already acted on its result
                raise asyncio.CancelledError
            return task
        finally:
            self._running = None
            running.done.set()
            if task.id in self._waiting:  # only now does it wait
                self._publish_task(task)

    async def _execute(self, step: Step, ctx: StepContext, timeout: float) -> StepResult:
        executor = self.executors.get(step)
        if executor is None:
            return StepResult(outcome=Outcome.crash, error=f"нет исполнителя шага {step.value}")
        try:
            async with asyncio.timeout(timeout):
                return await executor.execute(ctx)
        except TimeoutError:
            return StepResult(outcome=Outcome.crash, error=f"таймаут шага {step.value} ({timeout:g} с)")
        except Exception as exc:
            offline = getattr(exc, "offline", False)
            if not offline:
                log.exception("step %s crashed", step)
            error = f"{type(exc).__name__}: {exc}".encode("utf-8", "replace").decode()  # file names may be no text
            return StepResult(outcome=Outcome.crash, error=error, offline=offline)

    def _finish(self, task: Task, project, attempt: Attempt, result: StepResult) -> Task:
        step = Step(task.state.value)
        result = self.redactor.model(result)  # everything a step says is stored from here
        if result.head_commit and step != Step.DEV and result.head_commit != task.head_commit:
            result = StepResult(
                outcome=Outcome.crash, cost_usd=result.cost_usd,
                error=f"шаг {step.value} вернул коммит {result.head_commit} вместо {task.head_commit}",
            )
        transition = decide(
            task, step, result.outcome, project.enabled_steps, project.max_returns, result.findings,
            result.block_reason,
        )
        if result.block_reason is not None:
            if result.blocked_step is not None:  # where a retry goes on; a block normally means a new DEV round
                transition.blocked_step = result.blocked_step
        elif result.offline:  # nobody's fault: the same step again, later
            transition = Transition(new_state=task.state, returns=task.returns, crashes=task.crashes)
        else:
            _tell_why(transition, result)
        updates = {}
        if result.head_commit and step == Step.DEV:  # only DEV moves the head
            updates["head_commit"] = result.head_commit
        if result.pr_url:
            updates["pr_url"] = result.pr_url
        task = self.db.finish_step(attempt.id, result, transition, updates)
        self._publish_attempt(self.db.get_attempt(attempt.id))
        self._publish_task(task)
        return task

    # ---- control ----

    def _get(self, task_id: int) -> Task:
        task = self.db.get_task(task_id)
        if task is None:
            raise ApiError("not_found", f"task {task_id} not found")
        return task

    async def stop_task(self, task_id: int) -> Task:
        task = self._get(task_id)
        if task.state in (TaskState.HUMAN, TaskState.BLOCKED):
            raise ApiError("invalid_state", f"cannot stop a task in {task.state}")
        self._waiting.pop(task_id, None)
        self.db.update_task(task_id, paused=True)
        running = self._running
        if running is not None and running.task_id == task_id:
            running.stopped = True
            running.work.cancel()
            await running.done.wait()
        task = self._get(task_id)
        self._publish_task(task)
        return task

    async def resume_task(self, task_id: int) -> Task:
        task = self._get(task_id)
        if not task.paused:
            raise ApiError("invalid_state", f"task {task_id} is not paused")
        task = self.db.update_task(task_id, paused=False)
        self._publish_task(task)
        return task

    async def retry_task(self, task_id: int) -> Task:
        task = self._get(task_id)
        if task.state != TaskState.BLOCKED:
            raise ApiError("invalid_state", f"task {task_id} is {task.state}, not BLOCKED")
        t = retry_blocked(task)
        self._waiting.pop(task_id, None)
        if task.tainted:  # what was found in the abandoned branch is neither work for DEV nor news for the PR
            stale = [f.id for f in self.db.list_findings(task_id, FindingStatus.open) if f.id is not None]
            self.db.set_findings_status(stale, FindingStatus.fixed)
        # a secret in the branch history cannot be fixed by another commit: start again from the base commit
        clean = {"head_commit": None, "tainted": False} if task.tainted else {}
        task = self.db.update_task(
            task_id,
            state=t.new_state,
            returns=t.returns,
            crashes=t.crashes,
            blocked_reason=None,
            blocked_step=None,
            paused=False,
            **clean,
        )
        self._publish_task(task)
        return task

    async def recover(self) -> None:
        """At startup: attempts left `running` by a dead process become interrupted; the step re-runs."""
        for attempt in self.db.running_attempts():
            try:
                await self._recover(attempt)
            except Exception:  # one task must not keep the service from starting
                log.exception("could not recover attempt %s of task %s", attempt.id, attempt.task_id)

    async def _recover(self, attempt: Attempt) -> None:
        if attempt.agent_snapshot is not None:
            self.db.append_event(attempt.id, service_note("служба остановилась внезапно, последние действия могли не записаться"))
        self.db.interrupt_attempt(attempt.id)
        self._publish_attempt(self.db.get_attempt(attempt.id))
        task = self._get(attempt.task_id)
        self._publish_task(task)
        if self.on_recover is not None:
            res = self.on_recover(task)
            if inspect.isawaitable(res):
                async with asyncio.timeout(self.recover_timeout_s):
                    await res

    # ---- events ----

    def _publish_task(self, task: Task) -> None:
        self.bus.publish(TASK_CHANGED, self.with_waiting(task))

    def _publish_attempt(self, attempt: Attempt | None) -> None:
        if attempt is not None:
            self.bus.publish(ATTEMPT_CHANGED, attempt)
