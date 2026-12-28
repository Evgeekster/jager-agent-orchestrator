"""Service-owned bare mirror + agent-owned per-task clone; branches cross only as git bundles."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

from pydantic import BaseModel

from agent_orchestrator.models import (
    AgentSnapshot,
    Attempt,
    Attribution,
    AttributionKind,
    Config,
    Project,
    Task,
)

from agent_orchestrator.runner.claude import CHMOD_BIN, MKDIR_BIN, RM_BIN, build_env

from . import git

BASE_COMMIT_KEY = "ao.baseCommit"


class CloneInfo(BaseModel):
    path: Path
    branch: str
    base_commit: str


def branch_name(task: Task) -> str:
    return f"ao/task-{task.id}"


class Workspace:
    def __init__(self, config: Config) -> None:
        self.config = config
        self._locks: dict[str, asyncio.Lock] = {}

    # --- paths -------------------------------------------------------------------------
    def mirror_path(self, project: Project) -> Path:
        return self.config.mirror_root / f"{project.name}.git"

    def clone_path(self, project: Project, task: Task) -> Path:
        return self.config.clone_root / project.name / f"task-{task.id}"

    def _base_bundle(self, project: Project, task: Task) -> Path:
        return self.config.mirror_root / "bundles" / f"{project.name}-task-{task.id}-base.bundle"

    def _task_bundle(self, project: Project, task: Task) -> Path:
        return self.config.clone_root / project.name / "bundles" / f"{project.name}-task-{task.id}.bundle"

    def _lock(self, project: Project) -> asyncio.Lock:
        return self._locks.setdefault(project.name, asyncio.Lock())

    # --- process helpers ---------------------------------------------------------------
    async def _service_git(
        self, repo: Path, *args: str, env: dict[str, str] | None = None, secrets: tuple[str, ...] = (),
        check: bool = True,
    ) -> git.GitResult:
        return await git.run([self.config.git_bin, "-C", str(repo), *args], env=env, secrets=secrets, check=check)

    async def _agent(self, *argv: str, check: bool = True) -> git.GitResult:
        # sanitized env: service secrets must not reach agent-controlled git config/hooks
        return await git.run([*self.config.run_as, *argv], full_env=build_env({}), check=check)

    async def _agent_git(self, clone: Path, *args: str, check: bool = True) -> git.GitResult:
        return await self._agent(self.config.git_bin, "-C", str(clone), *args, check=check)

    # --- mirror ------------------------------------------------------------------------
    async def sync_mirror(self, project: Project) -> Path:
        async with self._lock(project):
            mirror = self.mirror_path(project)
            if not mirror.exists():
                mirror.parent.mkdir(parents=True, exist_ok=True)
                await git.run([self.config.git_bin, "init", "-q", "--bare", "-b", project.base_branch, str(mirror)])
            ref = f"refs/heads/{project.base_branch}"
            token = self.config.github_token()
            with git.credentials(project.remote_url, token) as env:
                await self._service_git(
                    mirror, "fetch", "-q", "--no-tags", project.remote_url, f"+{ref}:{ref}",
                    env=env, secrets=(token,) if token else (),
                )
            return mirror

    # --- clone -------------------------------------------------------------------------
    async def prepare_clone(self, project: Project, task: Task) -> CloneInfo:
        path, branch = self.clone_path(project, task), branch_name(task)
        existing = await self._agent_git(path, "config", "--get", BASE_COMMIT_KEY, check=False)
        if existing.code == 0 and existing.out.strip():
            return CloneInfo(path=path, branch=branch, base_commit=existing.out.strip())
        await self._agent(RM_BIN, "-rf", "--", str(path))  # leftovers of an interrupted preparation

        mirror = await self.sync_mirror(project)
        bundle = self._base_bundle(project, task)
        bundle.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(bundle.parent, 0o755)
        await self._service_git(mirror, "bundle", "create", "-q", str(bundle), f"refs/heads/{project.base_branch}")
        os.chmod(bundle, 0o644)

        await self._agent(MKDIR_BIN, "-p", "--", str(path.parent))
        await self._agent(
            self.config.git_bin, "-c", "core.hooksPath=/dev/null", "clone", "-q", "--no-tags",
            "--branch", project.base_branch, str(bundle), str(path),
        )
        await self._agent_git(path, "config", "core.hooksPath", "/dev/null")
        base = (await self._agent_git(path, "rev-parse", "HEAD")).out.strip()
        await self._agent_git(path, "remote", "remove", "origin")  # the agent has no remote to talk to
        await self._agent_git(path, "checkout", "-q", "-b", branch)
        await self._agent_git(path, "config", BASE_COMMIT_KEY, base)  # last: marks the clone as complete
        return CloneInfo(path=path, branch=branch, base_commit=base)

    async def head(self, project: Project, task: Task) -> str:
        return (await self._agent_git(self.clone_path(project, task), "rev-parse", "HEAD")).out.strip()

    async def checkpoint(self, project: Project, task: Task, attempt: Attempt, snapshot: AgentSnapshot) -> str:
        clone = self.clone_path(project, task)
        await self._agent_git(clone, "add", "-A")
        if not (await self._agent_git(clone, "status", "--porcelain")).out.strip():
            return await self.head(project, task)
        title = " ".join(task.title.split())
        email = re.sub(r"[^A-Za-z0-9._-]+", "-", snapshot.name) + "@agent-orchestrator.local"
        trailers = {
            "AO-Task": task.id, "AO-Attempt": attempt.id, "AO-Step": attempt.step.value,
            "AO-Agent": snapshot.name, "AO-Role": snapshot.role.value, "AO-Model": snapshot.model,
        }
        await self._agent_git(
            clone, "-c", f"user.name={snapshot.name}", "-c", f"user.email={email}",
            "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify",
            "-m", f"ao: задача #{task.id} {title} (попытка {attempt.number})",
            *[a for k, v in trailers.items() for a in ("--trailer", f"{k}: {v}")],
        )
        return await self.head(project, task)

    async def reset_to(self, project: Project, task: Task, sha: str) -> None:
        clone = self.clone_path(project, task)
        await self._agent_git(clone, "reset", "-q", "--hard", sha)
        await self._agent_git(clone, "clean", "-q", "-fdx")

    # --- diff --------------------------------------------------------------------------
    def _base(self, task: Task) -> str:
        if not task.base_commit:
            raise git.GitError(f"task {task.id} has no base_commit")
        return task.base_commit

    async def diff(self, project: Project, task: Task) -> str:
        clone = self.clone_path(project, task)
        await self._agent_git(clone, "add", "-A", "-N")  # make new files visible to `git diff`
        return (await self._agent_git(clone, "diff", "--no-renames", self._base(task))).out

    async def changed_files(self, project: Project, task: Task) -> list[str]:
        clone = self.clone_path(project, task)
        await self._agent_git(clone, "add", "-A", "-N")
        out = (await self._agent_git(clone, "diff", "--no-renames", "--name-only", "-z", self._base(task))).out
        return sorted(p for p in out.split("\0") if p)

    # --- attribution -------------------------------------------------------------------
    async def commit_subject(self, project: Project, task: Task, sha: str) -> str:
        return (await self._agent_git(self.clone_path(project, task), "log", "-1", "--format=%s", sha)).out.strip()

    async def blame(self, project: Project, task: Task, rev: str, file: str, line: int) -> Attribution:
        unknown = Attribution(kind=AttributionKind.unknown)
        if not task.base_commit or line < 1 or not file or rev.startswith("-"):
            return unknown
        clone = self.clone_path(project, task)
        res = await self._agent_git(clone, "blame", "--porcelain", "-L", f"{line},{line}", rev, "--", file, check=False)
        lines = res.out.split("\n")
        header = lines[0].split() if res.code == 0 and lines else []
        if not header or not re.fullmatch(r"[0-9a-f]{40,64}", header[0]) or set(header[0]) == {"0"}:
            return unknown
        sha = header[0]
        snippet = next((ln[1:] for ln in lines[1:] if ln.startswith("\t")), None)
        try:
            subject = await self.commit_subject(project, task, sha)
        except git.GitError:
            subject = None
        ancestor = await self._agent_git(clone, "merge-base", "--is-ancestor", sha, task.base_commit, check=False)
        if ancestor.code == 0:
            return Attribution(kind=AttributionKind.preexisting, commit=sha, commit_subject=subject, snippet=snippet)
        if ancestor.code != 1:
            return unknown
        trailer = (await self._agent_git(
            clone, "log", "-1", "--format=%(trailers:key=AO-Attempt,valueonly)", sha, check=False,
        )).out.strip()
        attempt_id = int(trailer) if trailer.isdigit() else None
        return Attribution(
            kind=AttributionKind.blame, commit=sha, commit_subject=subject, attempt_id=attempt_id, snippet=snippet,
        )

    # --- crossing the boundary ---------------------------------------------------------
    async def export_branch(self, project: Project, task: Task) -> str:
        """Bundle the task branch in the clone (as agent), fetch it into the mirror, return its sha."""
        clone, branch = self.clone_path(project, task), branch_name(task)
        bundle = self._task_bundle(project, task)
        await self._agent(MKDIR_BIN, "-p", "--", str(bundle.parent))
        await self._agent(CHMOD_BIN, "755", "--", str(bundle.parent))
        await self._agent_git(clone, "bundle", "create", "-q", str(bundle), f"refs/heads/{branch}")
        await self._agent(CHMOD_BIN, "644", "--", str(bundle))
        ref = f"refs/heads/{branch}"
        mirror = self.mirror_path(project)
        async with self._lock(project):
            await self._service_git(mirror, "fetch", "-q", "--no-tags", str(bundle), f"+{ref}:{ref}")
            return (await self._service_git(mirror, "rev-parse", ref)).out.strip()

    async def push_branch(self, project: Project, task: Task) -> None:
        ref = f"refs/heads/{branch_name(task)}"
        token = self.config.github_token()
        with git.credentials(project.remote_url, token) as env:
            await self._service_git(
                self.mirror_path(project), "push", "-q", project.remote_url, f"+{ref}:{ref}",
                env=env, secrets=(token,) if token else (),
            )
