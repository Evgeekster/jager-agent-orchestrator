"""Which steps a task has really passed. No Qt here.

A mark is a claim the user acts on when merging, so it comes from the attempts and not from the task's position.
"""

from __future__ import annotations

from collections.abc import Iterable

from agent_orchestrator.models import STEP_ORDER, Agent, Attempt, AttemptStatus, Outcome, Project, Role, Step, Task, TaskState, utcnow

NEVER = "не выполнялся"
FAILED = "не пройден"
OTHER_COMMIT = "проверен другой коммит"
NO_COMMIT = "не записано, какой коммит проверен"
UNKNOWN = "уточняется"
ROLE_OF = {
    Step.TESTS: Role.tester, Step.DEV: Role.dev, Step.REVIEW: Role.reviewer, Step.SECURITY: Role.security, Step.QA: Role.qa,
}


def doubts(task: Task, attempts: Iterable[Attempt]) -> dict[Step, str]:
    """Steps that did not pass on the task's current head, and why that is so."""
    last = {a.step: a for a in sorted(attempts, key=lambda a: a.id or 0) if a.status == AttemptStatus.finished}
    found = {}
    for step in STEP_ORDER:
        a = last.get(step)
        if a is None:
            found[step] = NEVER
        elif a.outcome != Outcome.ok:
            found[step] = FAILED
        elif step != Step.TESTS:  # tests are written before the code they are for
            sha = a.commit_sha if step == Step.DEV else a.base_sha
            if sha is None:
                found[step] = NO_COMMIT
            elif sha != task.head_commit:
                found[step] = OTHER_COMMIT
    return found


def waits_for_network(task: Task, running: bool = False) -> bool:
    """The service tries again by itself at `waiting_until`; once that time has come the task is in the queue again."""
    return not running and task.waiting_until is not None and task.waiting_until > utcnow()


def steps_of(project: Project | None) -> list[Step]:
    return project.enabled_steps if project else [s for s in STEP_ORDER if s not in (Step.TESTS, Step.QA)]


def missing_roles(project: Project | None, agents: Iterable[Agent], task: Task | None = None) -> list[tuple[Step, Role]]:
    """Steps `task`, or a new one, still has ahead and the project has no agent for."""
    if project is None or (task is not None and task.state == TaskState.HUMAN):
        return []
    steps = steps_of(project)
    if task is not None:
        at = task.blocked_step.value if task.state == TaskState.BLOCKED and task.blocked_step else task.state.value
        steps = steps[next((i for i, s in enumerate(steps) if s.value == at), 0):]
    there = {a.role for a in agents if a.active}
    return [(s, ROLE_OF[s]) for s in steps if s in ROLE_OF and ROLE_OF[s] not in there]


def missing_text(lacks: list[tuple[Step, Role]]) -> str:
    if not lacks:
        return ""
    names = ", ".join(role.value for _, role in lacks)
    return f"У проекта нет {'агента' if len(lacks) == 1 else 'агентов'} {names}: на шаге {lacks[0][0].value} задача остановится."


def doubts_text(found: dict[Step, str], project: Project | None) -> str:
    """`SECURITY не выполнялся; CHECKS, REVIEW: …`, or ''."""
    by_reason: dict[str, list[str]] = {}
    for step in steps_of(project):
        if step in found:
            by_reason.setdefault(found[step], []).append(step.value)
    return "; ".join(f"{', '.join(names)}: {reason}" for reason, names in by_reason.items())


def pipeline(task: Task, project: Project | None, running: bool, online: bool = True,
             attempts: list[Attempt] | None = None, stale: bool = False) -> list[tuple[Step, str, str, str]]:
    """(step, sign, tone, spoken word) for every step of the task's project.

    `attempts` None: not loaded yet. `stale`: they may be older than `task`, so a missing one proves nothing.
    """
    steps = steps_of(project)
    blocked = task.state == TaskState.BLOCKED
    at = task.blocked_step.value if blocked and task.blocked_step else task.state.value
    here = len(steps) if task.state == TaskState.HUMAN else next((i for i, s in enumerate(steps) if s.value == at), -1)
    unproven = doubts(task, attempts or [])
    out = []
    for i, step in enumerate(steps):
        if i < here:
            if step not in unproven:
                out.append((step, "✓", "ok", "пройден"))
            elif attempts is None or stale:
                out.append((step, "", "neutral", UNKNOWN))
            else:
                out.append((step, "!", "warn", unproven[step]))
        elif i > here:
            out.append((step, "", "neutral", "впереди"))
        elif blocked:
            out.append((step, "✕", "danger", "остановлен"))
        elif task.paused:
            out.append((step, "‖", "warn", "на паузе"))
        elif running:
            out.append((step, "●", "info", "идёт"))
        elif waits_for_network(task):
            out.append((step, "…", "warn", "ждёт сеть"))
        elif not online:
            out.append((step, "?", "neutral", "нет связи"))
        else:
            out.append((step, "…", "info", "ждёт очереди"))
    return out
