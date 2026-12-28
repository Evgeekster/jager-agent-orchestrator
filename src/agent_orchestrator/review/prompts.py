"""Prompts for the dev and reviewer agents, and the reviewer's structured-output schema."""

from __future__ import annotations

import re

from agent_orchestrator.models import Finding, FindingStatus, Severity, Task

FINDINGS_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": ["findings"],
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "title", "scenario"],
                "properties": {
                    "severity": {"type": "string", "enum": [s.value for s in Severity]},
                    "title": {"type": "string"},
                    "scenario": {"type": "string", "description": "What goes wrong, concretely."},
                    "file": {"type": "string", "description": "Path relative to the repository root."},
                    "line": {"type": "integer"},
                },
            },
        }
    },
}


def task_block(task: Task) -> str:
    criteria = "\n".join(f"- {c}" for c in task.acceptance_criteria)
    return f"# Task: {task.title}\n\n{task.description}\n\n## Acceptance criteria\n{criteria}\n"


def fenced(diff: str) -> str:
    """A code block the text inside cannot close."""
    longest = max((len(run) for run in re.findall(r"`+", diff)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}diff\n{diff}\n{fence}\n"


def _location(f: Finding) -> str:
    if not f.file:
        return ""
    return f" ({f.file}:{f.line})" if f.line else f" ({f.file})"


def dev_findings(findings: list[Finding]) -> list[Finding]:
    """The ones a DEV attempt is told to fix."""
    return [f for f in findings if f.status is FindingStatus.open and f.severity.blocking]


def build_dev_prompt(task: Task, open_findings: list[Finding]) -> str:
    parts = [task_block(task)]
    blocking = dev_findings(open_findings)
    if blocking:
        lines = [f"- [{f.severity.value}] {f.title}{_location(f)}: {f.scenario}" for f in blocking]
        parts.append("## Review findings\nFix these before anything else:\n" + "\n".join(lines) + "\n")
    parts.append(
        "## Rules\nImplement the task in the working tree. Do NOT run git commit or otherwise "
        "commit anything: the service commits your changes after you finish."
    )
    return "\n".join(parts)


def build_review_prompt(task: Task, diff: str) -> str:
    return (
        task_block(task)
        + "\n## Diff under review\n" + fenced(diff) + "\n"
        "## Rules\nReview only this diff against the task and its acceptance criteria. "
        "Report real defects as findings with severity critical, high, medium or low; "
        "return an empty list if there are none. Give file paths relative to the repository root. You cannot modify files."
    )
