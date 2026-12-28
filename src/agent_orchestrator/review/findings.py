"""Turning a reviewer's structured output into findings and a step outcome."""

from __future__ import annotations

from pydantic import ValidationError

from agent_orchestrator.models import FindingBase, FindingIn, Outcome
from agent_orchestrator.runner.base import RunResult


class ReviewParseError(Exception):
    pass


def parse_findings(result: RunResult) -> list[FindingIn]:
    """Validate against the agent-facing FindingBase only; attribution is never taken from the agent."""
    data = result.structured
    if data is None:
        raise ReviewParseError("reviewer returned no structured output")
    items = data.get("findings")
    if not isinstance(items, list):
        raise ReviewParseError("structured output has no 'findings' list")
    try:
        bases = [FindingBase.model_validate(item) for item in items]
    except ValidationError as e:
        raise ReviewParseError(f"invalid finding: {e}") from e
    return [FindingIn(**b.model_dump()) for b in bases]


def review_outcome(findings: list[FindingIn]) -> Outcome:
    return Outcome.fail if any(f.severity.blocking for f in findings) else Outcome.ok
