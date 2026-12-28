"""Service-owned bare mirror + agent-owned per-task clone; branches cross only as git bundles."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Mapping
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
                    mirror, "fetch", "-q", "--no-tags", "--", project.remote_url, f"+{ref}:{ref}",
                    env=env, secrets=(token,) if token else (),
                )
            return mirror

    # --- clone -------------------------------------------------------------------------
    async def prepare_clone(self, project: Project, task: Task) -> CloneInfo:
        """The task's clone, created if needed. Once the task has a base commit the DB value is the only
        truth: the clone's `ao.baseCommit` key (agent-writable) is just a "clone complete" marker, and a
        missing marker re-clones at the DB base, never at a newer one."""
        path, branch = self.clone_path(project, task), branch_name(task)
        base = task.base_commit
        if base:
            marker = await self._agent_git(path, "config", "--get", BASE_COMMIT_KEY, check=False)
            if marker.code == 0 and marker.out.strip():
                return CloneInfo(path=path, branch=branch, base_commit=base)
        await self._agent(RM_BIN, "-rf", "--", str(path))  # leftovers of an interrupted preparation

        mirror = await self.sync_mirror(project)
        if base and (await self._service_git(mirror, "cat-file", "-e", f"{base}^{{commit}}", check=False)).code != 0:
            raise git.GitError(f"базовый коммит {base} задачи {task.id} недоступен в зеркале")
        bundle = self._base_bundle(project, task)
        bundle.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(bundle.parent, 0o755)
        await self._service_git(mirror, "bundle", "create", "-q", str(bundle), f"refs/heads/{project.base_branch}")
        os.chmod(bundle, 0o644)

        await self._agent(MKDIR_BIN, "-p", "--", str(path.parent))
        await self._agent(
            self.config.git_bin, "-c", "core.hooksPath=/dev/null", "clone", "-q", "--no-tags",
            "--branch", project.base_branch, "--", str(bundle), str(path),
        )
        await self._agent_git(path, "config", "core.hooksPath", "/dev/null")
        if not base:
            base = (await self._agent_git(path, "rev-parse", "HEAD")).out.strip()
        elif (await self._agent_git(path, "cat-file", "-e", f"{base}^{{commit}}", check=False)).code != 0:
            raise git.GitError(f"базовый коммит {base} задачи {task.id} не входит в ветку {project.base_branch}")
        await self._agent_git(path, "remote", "remove", "origin")  # the agent has no remote to talk to
        await self._agent_git(path, "checkout", "-q", "-b", branch, base)
        await self._agent_git(path, "config", BASE_COMMIT_KEY, base)  # last: marks the clone as complete
        return CloneInfo(path=path, branch=branch, base_commit=base)

    async def head(self, project: Project, task: Task) -> str:
        return (await self._agent_git(self.clone_path(project, task), "rev-parse", "HEAD")).out.strip()

    async def _on_task_branch(self, clone: Path, task: Task, sha: str) -> None:
        """Point the task branch at `sha` and HEAD at the task branch, whatever the agent did to either."""
        ref = f"refs/heads/{branch_name(task)}"
        await self._agent_git(clone, "update-ref", "--no-deref", ref, sha)
        await self._agent_git(clone, "symbolic-ref", "HEAD", ref)

    async def checkpoint(
        self, project: Project, task: Task, attempt: Attempt, snapshot: AgentSnapshot, base: str
    ) -> str:
        """One service-authored commit on the task branch whose parent is `base` (the head the attempt
        started from) and whose tree is exactly the working tree. Whatever the agent committed, branched
        or staged itself does not count; returns `base` when the tree did not change."""
        clone = self.clone_path(project, task)
        await self._on_task_branch(clone, task, base)
        for state in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):  # never a second parent
            await self._agent_git(clone, "update-ref", "-d", state, check=False)
        await self._agent_git(clone, "read-tree", base)  # fresh index: no hidden assume-unchanged entries
        await self._agent_git(clone, "add", "-A")
        if (await self._agent_git(clone, "diff", "--cached", "--quiet", base, check=False)).code == 0:
            return base
        title = " ".join(task.title.split())
        email = re.sub(r"[^A-Za-z0-9._-]+", "-", snapshot.name) + "@agent-orchestrator.local"
        trailers = {
            "AO-Task": task.id, "AO-Attempt": attempt.id, "AO-Step": attempt.step.value,
            "AO-Agent": snapshot.name, "AO-Role": snapshot.role.value, "AO-Model": snapshot.model,
        }
        await self._agent_git(
            clone, "-c", f"user.name={snapshot.name}", "-c", f"user.email={email}",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-verify",
            "-m", f"ao: задача #{task.id} {title} (попытка {attempt.number})",
            *[a for k, v in trailers.items() for a in ("--trailer", f"{k}: {v}")],
        )
        sha = (await self._agent_git(clone, "rev-parse", "HEAD")).out.strip()
        parents = (await self._agent_git(clone, "rev-parse", f"{sha}^@")).out.split()
        if parents != [base]:
            raise git.GitError(f"коммит попытки {attempt.id} должен иметь единственного родителя {base}")
        return sha

    async def reset_to(self, project: Project, task: Task, sha: str) -> None:
        clone = self.clone_path(project, task)
        await self._on_task_branch(clone, task, sha)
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

    async def blame(
        self, project: Project, task: Task, rev: str, file: str, line: int, attempts: Mapping[str, int]
    ) -> Attribution:
        """Who introduced `file:line` at `rev`. `attempts` maps this task's attempt commits (from the DB)
        to attempt ids; commit trailers are informational only and never decide attribution."""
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
        if sha in attempts:
            return Attribution(
                kind=AttributionKind.blame, commit=sha, commit_subject=subject, attempt_id=attempts[sha],
                snippet=snippet,
            )
        ancestor = await self._agent_git(clone, "merge-base", "--is-ancestor", sha, task.base_commit, check=False)
        if ancestor.code == 0:
            return Attribution(kind=AttributionKind.preexisting, commit=sha, commit_subject=subject, snippet=snippet)
        return unknown

    # --- crossing the boundary ---------------------------------------------------------
    async def export_branch(self, project: Project, task: Task) -> str:
        """Bundle the task's DB head (as agent), fetch it into the mirror, check the mirror got exactly it."""
        if not task.head_commit:
            raise git.GitError(f"у задачи {task.id} нет проверенного коммита для публикации")
        clone, branch = self.clone_path(project, task), branch_name(task)
        ref = f"refs/heads/{branch}"
        bundle = self._task_bundle(project, task)
        await self._agent_git(clone, "update-ref", "--no-deref", ref, task.head_commit)
        await self._agent(MKDIR_BIN, "-p", "--", str(bundle.parent))
        await self._agent(CHMOD_BIN, "755", "--", str(bundle.parent))
        await self._agent_git(clone, "bundle", "create", "-q", str(bundle), ref)
        await self._agent(CHMOD_BIN, "644", "--", str(bundle))
        mirror = self.mirror_path(project)
        async with self._lock(project):
            await self._service_git(mirror, "fetch", "-q", "--no-tags", "--", str(bundle), f"+{ref}:{ref}")
            got = (await self._service_git(mirror, "rev-parse", "--verify", f"{ref}^{{commit}}")).out.strip()
        if got != task.head_commit:
            raise git.GitError(f"в зеркало попал {got} вместо проверенного {task.head_commit}")
        return got

    async def push_branch(self, project: Project, task: Task) -> None:
        ref = f"refs/heads/{branch_name(task)}"
        token = self.config.github_token()
        with git.credentials(project.remote_url, token) as env:
            await self._service_git(
                self.mirror_path(project), "push", "-q", "--", project.remote_url, f"+{ref}:{ref}",
                env=env, secrets=(token,) if token else (),
            )
