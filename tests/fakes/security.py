"""Stand-in for the SECURITY step until the real executor exists. Test code only."""
from __future__ import annotations

from agent_orchestrator.models import LogStream, Outcome, Step, StepResult
from agent_orchestrator.service.service import Service


class PassingSecurity:
    """Finds nothing and does not call claude, so FAKE_CLAUDE_SEQUENCE describes DEV and REVIEW runs only."""

    async def execute(self, ctx) -> StepResult:
        await ctx.log(LogStream.system, "stub security step")
        return StepResult(outcome=Outcome.ok, summary="замечаний нет")


class StubbedSecurityService(Service):
    def __init__(self, *args, **kw) -> None:
        super().__init__(*args, **kw)
        self.executors[Step.SECURITY] = PassingSecurity()  # the engine shares this dict
