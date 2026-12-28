"""PUBLISH step: export the task branch, push it, open (at most) one PR."""

from __future__ import annotations

from agent_orchestrator.models import FindingIn, Outcome, Project, StepResult, Task
from agent_orchestrator.workspace.git import GitError
from agent_orchestrator.workspace.githost import GitHost
from agent_orchestrator.workspace.workspace import Workspace, branch_name

from .github import GitHostError


def build_body(task: Task, minor_findings: list[FindingIn]) -> str:
    parts = [task.description, "## Критерии приёмки\n" + "\n".join(f"- {c}" for c in task.acceptance_criteria)]
    # a security finding has a category; the repository may be public, so only their number is told
    security = {(f.file, f.line, f.title) for f in minor_findings if f.category is not None}
    minor_findings = [f for f in minor_findings if f.category is None]
    if minor_findings:
        lines, seen = [], set()
        for f in minor_findings:
            if (key := (f.file, f.line, f.title)) in seen:  # re-reported in a later review round
                continue
            seen.add(key)
            where = f" (`{f.file}:{f.line}`)" if f.file and f.line else f" (`{f.file}`)" if f.file else ""
            lines.append(f"- **{f.severity.value}** {f.title}{where}: {f.scenario}")
        parts.append("## Замечания\n" + "\n".join(lines))
    if security:
        parts.append(f"Незначительных замечаний безопасности: {len(security)}. Подробности видит автор задачи.")
    return "\n\n".join(parts) + "\n"


async def publish(
    workspace: Workspace, githost: GitHost, project: Project, task: Task, minor_findings: list[FindingIn]
) -> StepResult:
    branch = branch_name(task)
    try:
        head = await workspace.export_branch(project, task)
        await workspace.push_branch(project, task)
        pr = await githost.find_open_pr(project.repo, branch)
        if pr is None:
            pr = await githost.create_pr(
                project.repo, branch, project.base_branch, workspace.redactor.redact(task.title),
                workspace.redactor.redact(build_body(task, minor_findings)),
            )
    except (GitError, GitHostError) as e:
        return StepResult(outcome=Outcome.crash, error=str(e), offline=e.offline)
    return StepResult(outcome=Outcome.ok, summary=f"PR: {pr.url}", head_commit=head, pr_url=pr.url)
