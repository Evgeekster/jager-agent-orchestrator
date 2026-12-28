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


def fenced(diff: str, language: str = "diff") -> str:
    """A code block the text inside cannot close."""
    longest = max((len(run) for run in re.findall(r"`+", diff)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{diff}\n{fence}\n"


def _location(f: Finding) -> str:
    if not f.file:
        return ""
    return f" ({f.file}:{f.line})" if f.line else f" ({f.file})"


def dev_findings(findings: list[Finding]) -> list[Finding]:
    """The ones a DEV attempt is told to fix."""
    return [f for f in findings if f.status is FindingStatus.open and f.severity.blocking]


def build_dev_prompt(task: Task, open_findings: list[Finding], guidance: tuple[str, str] | None = None) -> str:
    """`guidance`: name and text of the project's CLAUDE.md. Claude is not left to load it by itself: together with
    it come hooks, skills and settings, and the versions agents of this task have written."""
    parts = [task_block(task)]
    if guidance:
        parts.append(f"## Project guidance\n{guidance[0]} of the repository, as of the commit this task started from:\n"
                     + fenced(guidance[1], "markdown"))
    blocking = dev_findings(open_findings)
    if blocking:
        lines = [f"- [{f.severity.value}] {f.title}{_location(f)}: {f.scenario}" for f in blocking]
        parts.append("## Review findings\nFix these before anything else:\n" + "\n".join(lines) + "\n")
    parts.append(
        "## Rules\nImplement the task in the working tree. Do NOT run git commit or otherwise "
        "commit anything: the service commits your changes after you finish."
    )
    return "\n".join(parts)


def repository_note(path: str) -> str:
    """Read-only agents start outside the repository."""
    return f"The repository is at {path}: read files there by absolute path.\n"


def build_review_prompt(task: Task, diff: str, repository: str) -> str:
    return (
        task_block(task)
        + "\n" + repository_note(repository) + "\n## Diff under review\n" + fenced(diff) + "\n"
        "## Rules\nReview only this diff against the task and its acceptance criteria. "
        "Report real defects as findings with severity critical, high, medium or low; "
        "return an empty list if there are none. Give file paths relative to the repository root. You cannot modify files."
    )
