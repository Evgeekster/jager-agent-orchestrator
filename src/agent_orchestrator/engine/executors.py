"""Step executor contract: what the engine hands to a step and what it expects back."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from agent_orchestrator.models import Agent, Attempt, Check, Finding, Project, StepResult, Task
from agent_orchestrator.runner.base import LineCallback


@dataclass
class StepContext:
    project: Project
    task: Task
    attempt: Attempt
    checks: list[Check]
    agent: Agent | None
    findings: list[Finding]  # open findings of the task
    log: LineCallback  # writes to the db and publishes a `log` event


class StepExecutor(Protocol):
    async def execute(self, ctx: StepContext) -> StepResult: ...
