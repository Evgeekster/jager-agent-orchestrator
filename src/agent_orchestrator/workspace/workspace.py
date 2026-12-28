"""Service-owned bare mirror + per-task clone; branches cross only as git bundles.

Every git command on a clone runs in the sandbox (profile `git`, no network). The agent can write the working
tree but not `.git`, so the clone's configuration, hooks, refs and objects are the service's own."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Protocol, TypeVar

from pydantic import BaseModel

from agent_orchestrator.db.history import DIFF_MAX_BYTES
from agent_orchestrator.diffs import Binary, DiffRenderer, RenderedDiff
from agent_orchestrator.models import (
    AgentSnapshot,
    Attempt,
    Attribution,
    AttributionKind,
    CommitFile,
    Config,
    Project,
    Task,
)

from agent_orchestrator.security.redact import Redactor
from agent_orchestrator.security.secrets import OWN_TOKEN, OwnTokenSearch, SecretHit, SecretScanner
from agent_orchestrator.sandbox.base import Profile, Sandbox, SandboxError, SandboxProcess, SandboxSpec, without_noise

from . import git
from .shown import DiffLedger, declared, not_shown
from .worktree import remove_special, remove_tree, scan

T = TypeVar("T")
BASE_COMMIT_KEY = "ao.baseCommit"
GITLINK = "160000"
_NOT_A_NAME = re.compile(r"\\x[0-9a-f]{2}")  # how a name that is no UTF-8 is written; no way back from there
# What a reviewer or the history sees: no attribute or driver may hide a change.
DIFF = ("diff", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv", "--ignore-submodules=dirty")
STREAM_LIMIT = 2**20
CHUNK = 2**20
HISTORY_DIFF_BYTES = DIFF_MAX_BYTES + 64 * 1024  # more than is kept: a token at the cut must be recognisable
GUIDANCE = ("CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md")  # the first one counts, as for Claude itself
GUIDANCE_MAX_BYTES = 64 * 1024


class SecretsFound(Exception):
    """The working tree holds secrets, so no commit was made. The message names places and kinds, not values."""

    def __init__(self, hits: list[SecretHit]) -> None:
        self.hits = hits
        places = ", ".join(f"{h.file}:{h.line} ({h.kind})" for h in hits[:10])
        more = f" и ещё {len(hits) - 10}" if len(hits) > 10 else ""
        text = f"в изменениях найдены секреты, коммит не создан: {places}{more}"
        if files := list(dict.fromkeys(h.file for h in hits if h.kind != OWN_TOKEN and h.line)):
            named = ", ".join(f'"{f}"' for f in files[:3]) + ("" if len(files) <= 3 else ", …")
            text += (f". Если это не настоящие секреты, добавьте {named} в исключения проекта: secret_exceptions "
                     "в файле проекта, затем ao project save")
        super().__init__(text)


class TreeRefused(git.GitError):
    """The working tree holds something no commit is made of; the next DEV attempt can fix it."""


class _Reader(Protocol):
    def feed(self, data: bytes) -> None: ...

    def close(self) -> None: ...


@contextlib.contextmanager
def _input(data: bytes | None) -> Iterator[int]:
    if data is None:
        yield asyncio.subprocess.DEVNULL
        return
    fd = os.memfd_create("ao-input", os.MFD_CLOEXEC)
    try:
        with open(fd, "wb", closefd=False) as f:
            f.write(data)
        os.lseek(fd, 0, os.SEEK_SET)
        yield fd
    finally:
        os.close(fd)


async def _in_thread(work: Callable[..., T], *args: object) -> T:
    """`work` changes a clone. A thread cannot be stopped, so a cancelled caller waits for its end: nothing else may
    start in that clone before."""
    running = asyncio.ensure_future(asyncio.to_thread(work, *args))
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        while not running.done():
            with contextlib.suppress(asyncio.CancelledError):  # asked once more: the answer is the same
                await asyncio.wait({running})
        if not running.cancelled():
            running.exception()  # seen
        raise


def _printable(path: str) -> str:
    """A file name as the kernel gave it may hold bytes that are no text."""
    return os.fsencode(path).decode(errors="backslashreplace")


class CloneInfo(BaseModel):
    path: Path
    branch: str
    base_commit: str


def branch_name(task: Task) -> str:
    return f"ao/task-{task.id}"


class Workspace:
    def __init__(self, config: Config, sandbox: Sandbox, redactor: Redactor | None = None) -> None:
        self.redactor = redactor or Redactor(config.tokens())
        self.config = config
        self.sandbox = sandbox
        self._locks: dict[str, asyncio.Lock] = {}
        self.git_timeout_s = git.TIMEOUT_S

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
        check: bool = True, timeout_s: float | None = None,
    ) -> git.GitResult:
        return await git.run(
            [self.config.git_bin, *git.HARDENED, "-C", str(repo), *args], env=env, secrets=secrets, check=check,
            redact=self.redactor.redact, timeout_s=timeout_s or self.git_timeout_s,
        )

    async def _start(
        self, clone: Path, argv: Sequence[str], stdin: int, stdout: int, ro_binds: tuple[Path, ...] = ()
    ) -> SandboxProcess:
        spec = SandboxSpec(
            profile=Profile.git, clone=clone, argv=list(argv), env=dict(git.CLEAN_ENV), ro_binds=list(ro_binds)
        )
        try:
            return await self.sandbox.start(
                spec, stdin=stdin, stdout=stdout, stderr=asyncio.subprocess.PIPE, limit=STREAM_LIMIT
            )
        except SandboxError as e:
            raise git.GitError(str(e)) from None

    async def _clone_run(
        self, clone: Path, argv: Sequence[str], *, check: bool = True, ro_binds: tuple[Path, ...] = (),
        stdout: int | None = None, data: bytes | None = None,
    ) -> git.GitResult:
        """One command inside the clone's sandbox; `stdout` may be a descriptor to write to, `data` is its input."""
        with _input(data) as stdin:
            process = await self._start(clone, argv, stdin, asyncio.subprocess.PIPE if stdout is None else stdout, ro_binds)
        try:
            async with asyncio.timeout(self.git_timeout_s):
                out, err = await process.proc.communicate()
        except TimeoutError:
            raise self._too_slow(argv) from None
        finally:
            await process.close()
        return git.result_of(argv, process.proc.returncode, out, self._quiet(err),  # type: ignore[arg-type]
                             check=check, redact=self.redactor.redact)

    def _too_slow(self, argv: Sequence[str]) -> git.GitError:
        return git.GitError(self.redactor.redact(str(git.too_slow(argv, self.git_timeout_s))))

    @staticmethod
    def _quiet(err: bytes) -> bytes:
        return without_noise(err.decode("utf-8", "surrogateescape")).encode("utf-8", "surrogateescape")

    async def _clone_git(
        self, clone: Path, *args: str, check: bool = True, ro_binds: tuple[Path, ...] = (), stdout: int | None = None,
        data: bytes | None = None,
    ) -> git.GitResult:
        return await self._clone_run(clone, [self.config.git_bin, *git.HARDENED, *args], check=check, ro_binds=ro_binds,
                                     stdout=stdout, data=data)

    async def _feed(self, clone: Path, reader: _Reader, *args: str) -> None:
        """Hand the output of a git command to `reader` as it arrives: there may be more than fits into memory."""
        argv = [self.config.git_bin, *git.HARDENED, *args]
        process = await self._start(clone, argv, asyncio.subprocess.DEVNULL, asyncio.subprocess.PIPE)
        errors = asyncio.create_task(process.proc.stderr.read())  # type: ignore[union-attr]
        try:
            async with asyncio.timeout(self.git_timeout_s):
                while chunk := await process.proc.stdout.read(CHUNK):  # type: ignore[union-attr]
                    await asyncio.to_thread(reader.feed, chunk)
                await asyncio.to_thread(reader.close)
                code, err = await process.proc.wait(), await errors
        except TimeoutError:
            raise self._too_slow(argv) from None
        finally:
            errors.cancel()
            await process.close()
        git.result_of(argv, code, b"", self._quiet(err), redact=self.redactor.redact)

    # --- mirror ------------------------------------------------------------------------
    async def sync_mirror(self, project: Project) -> Path:
        if (problem := git.remote_url_problem(project.remote_url)) is not None:  # saved by an older version
            raise git.GitError(problem)
        async with self._lock(project):
            mirror = self.mirror_path(project)
            if not mirror.exists():
                mirror.parent.mkdir(parents=True, exist_ok=True)
                await git.run([self.config.git_bin, "init", "-q", "--bare", "-b", project.base_branch, str(mirror)],
                              timeout_s=self.git_timeout_s)
            ref = f"refs/heads/{project.base_branch}"
            token = self.config.github_token()
            with git.credentials(project.remote_url, token) as env:
                await self._service_git(
                    mirror, "fetch", "-q", "--no-tags", "--", project.remote_url, f"+{ref}:{ref}",
                    env=env, secrets=(token,) if token else (), timeout_s=git.NETWORK_TIMEOUT_S,
                )
            return mirror

    # --- clone -------------------------------------------------------------------------
    async def prepare_clone(self, project: Project, task: Task) -> CloneInfo:
        """The task's clone, created if needed. Once the task has a base commit the DB value is the only
        truth: the clone's `ao.baseCommit` key is just a "clone complete" marker, and a clone without it is
        made again at the DB base, never at a newer one."""
        path, branch = self.clone_path(project, task), branch_name(task)
        base = task.base_commit
        if base and (path / ".git").is_dir():
            marker = await self._clone_git(path, "config", "--get", BASE_COMMIT_KEY, check=False)
            if marker.code == 0 and marker.out.strip():
                return CloneInfo(path=path, branch=branch, base_commit=base)
            if marker.code != 1:  # 1: no such key; anything else says nothing about the clone
                raise git.GitError(f"не удалось проверить клон {path}: код {marker.code} {marker.err.strip()}")
        await _in_thread(remove_tree, path)  # leftovers of an interrupted preparation

        mirror = await self.sync_mirror(project)
        if base and (await self._service_git(mirror, "cat-file", "-e", f"{base}^{{commit}}", check=False)).code != 0:
            raise git.GitError(f"базовый коммит {base} задачи {task.id} недоступен в зеркале")
        bundle = self._base_bundle(project, task)
        bundle.parent.mkdir(parents=True, exist_ok=True)
        await self._service_git(mirror, "bundle", "create", "-q", str(bundle), f"refs/heads/{project.base_branch}")

        path.mkdir(parents=True)
        await self._clone_git(
            path, "clone", "-q", "--no-tags", "--branch", project.base_branch, "--", str(bundle), ".", ro_binds=(bundle,)
        )
        await self._clone_git(path, "config", "core.hooksPath", "/dev/null")
        if not base:
            base = (await self._clone_git(path, "rev-parse", "HEAD")).out.strip()
        elif (await self._clone_git(path, "cat-file", "-e", f"{base}^{{commit}}", check=False)).code != 0:
            raise git.GitError(f"базовый коммит {base} задачи {task.id} не входит в ветку {project.base_branch}")
        await self._clone_git(path, "remote", "remove", "origin")  # the agent has no remote to talk to
        await self._clone_git(path, "checkout", "-q", "-b", branch, base)
        await self._clone_git(path, "config", BASE_COMMIT_KEY, base)  # last: marks the clone as complete
        return CloneInfo(path=path, branch=branch, base_commit=base)

    async def guidance(self, project: Project, task: Task) -> tuple[str, str] | None:
        """(name, text) of the project's instructions for agents, from the base commit: what agents of this task
        wrote does not count. Symlinks are not followed and `@imports` are not expanded."""
        clone, base = self.clone_path(project, task), self._base(task)
        rows = (await self._clone_git(clone, "ls-tree", "-z", base, "--", *GUIDANCE)).out.split("\0")
        blobs = {path: meta.split()[2] for meta, _, path in (r.partition("\t") for r in rows) if meta.startswith("100")}
        for name in GUIDANCE:
            if name in blobs:
                text = (await self._clone_git(clone, "cat-file", "blob", blobs[name])).out
                raw = text.encode()
                if len(raw) > GUIDANCE_MAX_BYTES:
                    text = raw[:GUIDANCE_MAX_BYTES].decode(errors="ignore") + f"\n[{name} is longer, read the rest in the file]"
                return (name, text) if text.strip() else None
        return None

    async def head(self, project: Project, task: Task) -> str:
        return (await self._clone_git(self.clone_path(project, task), "rev-parse", "HEAD")).out.strip()

    async def _on_task_branch(self, clone: Path, task: Task, sha: str) -> None:
        """Point the task branch at `sha` and HEAD at the task branch, whatever the agent did to either."""
        ref = f"refs/heads/{branch_name(task)}"
        await self._clone_git(clone, "update-ref", "--no-deref", ref, sha)
        await self._clone_git(clone, "symbolic-ref", "HEAD", ref)

    async def _no_nested_repositories(self, clone: Path) -> None:
        """git would run inside a nested repository with that repository's own, agent-written configuration,
        and would commit it as an opaque link: refuse before any git command looks at the tree."""
        if nested := (await _in_thread(scan, clone)).nested:
            names = ", ".join(map(_printable, nested[:5]))
            raise TreeRefused(f"вложенный git-репозиторий не принимается, удалите его каталог .git: {names}")

    async def _drop_ignored_repositories(self, clone: Path) -> None:
        """Build tools leave checkouts in ignored directories. Those cannot reach the commit, but `add` would
        still look into them: remove their `.git`. The walk follows no symlink, so every path is really inside
        the clone, and the sandbox has nothing else to delete from."""
        nested = (await _in_thread(scan, clone)).nested
        if not nested:
            return
        listed = await self._clone_git(clone, "check-ignore", "-z", "--stdin", check=False,
                                       data=b"".join(os.fsencode(n) + b"\0" for n in nested))
        if listed.code not in (0, 1):  # 1: none of them
            raise git.GitError(f"не удалось проверить вложенные репозитории: {listed.err.strip()}")
        ignored = set(listed.raw.split(b"\0"))
        paths = [f"./{n}/.git" for n in nested if os.fsencode(n) in ignored]
        for i in range(0, len(paths), 100):
            await self._clone_run(clone, ["/bin/rm", "-rf", "--", *paths[i:i + 100]])

    async def drop_special(self, clone: Path) -> list[str]:
        """Remove FIFOs, sockets and devices: git waits forever for a FIFO named .gitignore or .gitattributes, and
        no commit can hold any of them. Returns their names."""
        special = (await _in_thread(scan, clone)).special
        await _in_thread(remove_special, clone, special)
        return special

    async def _stage(self, clone: Path, task: Task, base: str) -> None:
        """Index = exactly the working tree, on the task branch at `base`."""
        if special := await self.drop_special(clone):
            # git gives the names back byte for byte; reading a tree object does not touch the working tree
            tracked = set((await self._clone_git(clone, "ls-tree", "-r", "-t", "-z", "--name-only", base)).raw.split(b"\0"))
            if lost := [n for n in special if os.fsencode(n) in tracked]:
                raise TreeRefused("файлы проекта заменены каналом, сокетом или устройством, верните обычные файлы: "
                                  + ", ".join(map(_printable, lost[:5])))
        await self._drop_ignored_repositories(clone)
        await self._no_nested_repositories(clone)
        await self._on_task_branch(clone, task, base)
        for state in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):  # never a second parent
            await self._clone_git(clone, "update-ref", "-d", state, check=False)
        await self._clone_git(clone, "read-tree", base)  # fresh index: no hidden assume-unchanged entries
        added = await self._clone_git(clone, "add", "-A", check=False)
        if added.code != 0:
            raise TreeRefused(f"git не принял рабочую папку: {self.redactor.redact(added.err.strip())[-git.ERROR_MAX:]}")
        raw = (await self._clone_git(clone, "diff", "--cached", "--raw", "--no-renames", "-z", base)).out.split("\0")
        for meta, path in zip(raw[::2], raw[1::2]):
            if meta.split()[1] == GITLINK:
                raise TreeRefused(f"изменение подмодуля не принимается, верните прежний: {path}")

    async def _new_secrets(self, project: Project, clone: Path, base: str) -> list[SecretHit]:
        """In the staged change. A value that the base commit holds already is no news: it is published."""
        scanner = SecretScanner(self.redactor.values, project.secret_exceptions)
        await self._feed(clone, scanner, *DIFF, "--cached", "--text", "-U0", base)
        if not (values := {v for h in scanner.hits for v in h.values}):
            return scanner.hits
        found = await self._clone_git(  # the values go through stdin: a command line is no place for them
            clone, "grep", "--no-color", "-a", "-h", "-o", "-F", "-f", "-", base, check=False,
            data="\n".join(sorted(values, key=len, reverse=True)).encode(),
        )
        if found.code not in (0, 1):
            raise git.GitError(f"не удалось проверить базовый коммит: {self.redactor.redact(found.err.strip())}")
        lines = set(found.out.split("\n"))
        old = {v for v in values if v in lines or any(v in ln for ln in lines)}
        return [h for h in scanner.hits if h.kind == OWN_TOKEN or not old.issuperset(h.values)]

    async def checkpoint(
        self, project: Project, task: Task, attempt: Attempt, snapshot: AgentSnapshot, base: str
    ) -> str:
        """One service-authored commit on the task branch whose parent is `base` (the head the attempt
        started from) and whose tree is exactly the working tree. Whatever the agent committed, branched
        or staged itself does not count; returns `base` when the tree did not change.
        Raises SecretsFound instead of committing a secret."""
        clone = self.clone_path(project, task)
        await self._stage(clone, task, base)
        if (await self._clone_git(clone, "diff", "--cached", "--quiet", base, check=False)).code == 0:
            return base
        if hits := await self._new_secrets(project, clone, base):
            raise SecretsFound(hits)
        title = self.redactor.redact(" ".join(task.title.split()))
        email = re.sub(r"[^A-Za-z0-9._-]+", "-", snapshot.name) + "@agent-orchestrator.local"
        trailers = {
            "AO-Task": task.id, "AO-Attempt": attempt.id, "AO-Step": attempt.step.value,
            "AO-Agent": snapshot.name, "AO-Role": snapshot.role.value, "AO-Model": snapshot.model,
        }
        await self._clone_git(
            clone, "-c", f"user.name={snapshot.name}", "-c", f"user.email={email}",
            "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify",
            "-m", f"ao: задача #{task.id} {title} (попытка {attempt.number})",
            *[a for k, v in trailers.items() for a in ("--trailer", f"{k}: {v}")],
        )
        sha = (await self._clone_git(clone, "rev-parse", "HEAD")).out.strip()
        parents = (await self._clone_git(clone, "rev-parse", f"{sha}^@")).out.split()
        if parents != [base]:
            raise git.GitError(f"коммит попытки {attempt.id} должен иметь единственного родителя {base}")
        return sha

    async def reset_to(self, project: Project, task: Task, sha: str) -> None:
        clone = self.clone_path(project, task)
        await self.drop_special(clone)  # makes everything readable as well, or `clean` would stop
        for lock in (*(clone / ".git").glob("*.lock"), *(clone / ".git/refs/heads").rglob("*.lock")):
            lock.unlink(missing_ok=True)  # of a git that was killed: only the service writes there, one step at a time
        await self._on_task_branch(clone, task, sha)
        await self._clone_git(clone, "reset", "-q", "--hard", sha)
        await self._clone_git(clone, "clean", "-q", "-ffdx")  # the second f: nested repositories too

    # --- diff --------------------------------------------------------------------------
    def _base(self, task: Task) -> str:
        if not task.base_commit:
            raise git.GitError(f"task {task.id} has no base_commit")
        return task.base_commit

    async def _diff(self, project: Project, task: Task, rev: str | None, *options: str) -> str:
        """base..rev, or base..working tree without `rev`."""
        clone, base = self.clone_path(project, task), self._base(task)
        if rev is None:
            await self.drop_special(clone)
            await self._no_nested_repositories(clone)
            await self._clone_git(clone, "add", "-A", "-N")  # make new files visible to `git diff`
        return (await self._clone_git(clone, *DIFF, *options, base, *([rev] if rev else []), "--")).out

    async def rendered_diff(self, project: Project, task: Task, old: str, new: str, limit: int | None = None) -> RenderedDiff:
        """old..new for a reader. `--text`: a file marked binary (or `-diff`) in .gitattributes must not hide its
        changes; the content alone decides, and then the reader is told what is not shown."""
        clone, renderer = self.clone_path(project, task), DiffRenderer(limit)
        await self._feed(clone, renderer, *DIFF, "--text", "--full-index", old, new, "--")
        blobs = sorted({p.blob for p in renderer.parts if isinstance(p, Binary) and set(p.blob) != {"0"}})
        known: dict[str, list[str]] = {}  # abbreviated name -> [full name, type, size]
        if blobs:
            listed = await self._clone_git(clone, "cat-file", "--batch-check", data="\n".join(blobs).encode() + b"\n")
            known = dict(zip(blobs, (row.split() for row in listed.out.splitlines())))

        def text(part: str | Binary) -> str:
            if isinstance(part, str):
                return part
            if part.blob not in known:
                return "[binary file deleted, its content is not shown]\n"
            return (f"[binary file, its content is NOT SHOWN: {known[part.blob][-1]} bytes, git blob {known[part.blob][0]}. "
                    "Source code, scripts and configuration are never binary: such a file is a finding]\n")

        return RenderedDiff("".join(map(text, renderer.parts)), renderer.size, renderer.complete, renderer.sizes)

    async def not_shown(self, project: Project, task: Task, old: str, new: str, text: str) -> str | None:
        """What of old..new a reader of `text` would miss, by git's own account; None: nothing."""
        clone, ledger = self.clone_path(project, task), DiffLedger(len(text.encode()) + 1)
        await self._feed(clone, ledger, *DIFF, "--text", "--full-index", old, new, "--")
        numbers = (await self._clone_git(clone, *DIFF, "--numstat", "-z", old, new, "--")).raw
        sizes = {}
        if blobs := sorted(set(declared(text))):
            listed = await self._clone_git(clone, "cat-file", "--batch-check=%(objectname) %(objectsize)",
                                           data="\n".join(blobs).encode() + b"\n")
            sizes = {name: int(size) for name, size in (row.split() for row in listed.out.splitlines()) if size.isdigit()}
        return await asyncio.to_thread(not_shown, text, ledger, numbers, sizes)

    async def diff(self, project: Project, task: Task, rev: str | None = None) -> str:
        if rev is None:
            return await self._diff(project, task, None, "--text")
        return (await self.rendered_diff(project, task, self._base(task), rev)).text

    async def changed_files(self, project: Project, task: Task, rev: str | None = None) -> list[str]:
        out = await self._diff(project, task, rev, "--name-only", "-z")
        return sorted(p for p in out.split("\0") if p)

    async def commit_diff(self, project: Project, task: Task, parent: str, sha: str) -> str:
        """For the history: the change of one DEV commit, a little more than is kept. The caller redacts and truncates."""
        return (await self.rendered_diff(project, task, parent, sha, HISTORY_DIFF_BYTES)).text

    async def branch_commits(self, project: Project, task: Task, rev: str) -> list[tuple[str, str]]:
        """(parent, sha) of every commit publishing `rev` would add to the base, oldest first."""
        out = (await self._clone_git(
            self.clone_path(project, task), "rev-list", "--reverse", "--parents", f"{self._base(task)}..{rev}", "--"
        )).out
        return [(row.split()[1], row.split()[0]) for row in out.splitlines()]

    async def branch_touches(self, project: Project, task: Task, rev: str, file: str) -> bool:
        """Whether any commit publishing `rev` would add changes `file`, even if a later one undoes it."""
        out = (await self._clone_git(
            self.clone_path(project, task), "--literal-pathspecs", "rev-list", "-1", f"{self._base(task)}..{rev}", "--", file
        )).out
        return bool(out.strip())

    async def commit_files(self, project: Project, task: Task, parent: str, sha: str) -> list[CommitFile]:
        """For the history: files of one DEV commit and how many lines of each `commit_diff` shows (None: binary)."""
        clone, renderer = self.clone_path(project, task), DiffRenderer(0)
        await self._feed(clone, renderer, *DIFF, "--text", parent, sha, "--")
        names = (await self._clone_git(clone, *DIFF, "--name-only", "-z", parent, sha, "--")).out
        files = []
        for path in filter(None, names.split("\0")):  # git's own --numstat has no numbers for what attributes call binary
            hidden, (added, deleted) = renderer.hidden.get(path), renderer.lines.get(path, (0, 0))
            files.append(CommitFile(path=path, added=None if hidden == "all" else added, deleted=None if hidden else deleted))
        return files

    # --- attribution -------------------------------------------------------------------
    async def commit_subject(self, project: Project, task: Task, sha: str) -> str:
        return (await self._clone_git(self.clone_path(project, task), "log", "-1", "--format=%s", sha)).out.strip()

    async def _blame_line(self, clone: Path, rev: str, file: str, line: int) -> list[str]:
        if _NOT_A_NAME.search(file):  # git would take it literally and might find another file
            return [""]
        res = await self._clone_git(clone, "blame", "--porcelain", "-L", f"{line},{line}", rev, "--", file, check=False)
        return res.out.split("\n") if res.code == 0 else [""]

    async def raw_line(self, project: Project, task: Task, rev: str, file: str, line: int) -> str | None:
        """`file:line` at `rev`, not redacted: only to find it elsewhere, never to store or show."""
        lines = await self._blame_line(self.clone_path(project, task), rev, file, line)
        return next((ln[1:] for ln in lines if ln.startswith("\t")), None)

    async def holds_own_token(self, project: Project, task: Task, rev: str, file: str) -> bool:
        if _NOT_A_NAME.search(file):  # cannot be looked up: assume the worst
            return True
        search = OwnTokenSearch(self.redactor.values)
        try:
            await self._feed(self.clone_path(project, task), search, "cat-file", "blob", f"{rev}:{file}")
        except git.GitError:  # no such file there, or it could not be read
            there = await self._clone_git(self.clone_path(project, task), "ls-tree", "-z", rev, "--", f":(literal){file}", check=False)
            return there.code != 0 or bool(there.raw)
        return search.found

    async def blame(
        self, project: Project, task: Task, rev: str, file: str, line: int, attempts: Mapping[str, int]
    ) -> Attribution:
        """Who introduced `file:line` at `rev`. `attempts` maps this task's attempt commits (from the DB)
        to attempt ids; commit trailers are informational only and never decide attribution."""
        unknown = Attribution(kind=AttributionKind.unknown)
        if not task.base_commit or line < 1 or not file or rev.startswith("-"):
            return unknown
        clone = self.clone_path(project, task)
        lines = await self._blame_line(clone, rev, file, line)
        header = lines[0].split()
        if not header or not re.fullmatch(r"[0-9a-f]{40,64}", header[0]) or set(header[0]) == {"0"}:
            return unknown
        sha = header[0]
        snippet = next((self.redactor.redact(ln[1:]) for ln in lines[1:] if ln.startswith("\t")), None)
        name = next((ln.removeprefix("filename ") for ln in lines[1:] if ln.startswith("filename ")), file)
        origin = name if name != file else None
        try:
            subject = await self.commit_subject(project, task, sha)
        except git.GitError:
            subject = None
        if sha in attempts:
            return Attribution(
                kind=AttributionKind.blame, commit=sha, commit_subject=subject, attempt_id=attempts[sha],
                snippet=snippet, origin_file=origin,
            )
        ancestor = await self._clone_git(clone, "merge-base", "--is-ancestor", sha, task.base_commit, check=False)
        if ancestor.code == 0:
            return Attribution(kind=AttributionKind.preexisting, commit=sha, commit_subject=subject, snippet=snippet,
                               origin_file=origin)
        return unknown

    # --- crossing the boundary ---------------------------------------------------------
    async def export_branch(self, project: Project, task: Task) -> str:
        """Bundle the task's DB head, fetch it into the mirror, check the mirror got exactly it."""
        if not task.head_commit:
            raise git.GitError(f"у задачи {task.id} нет проверенного коммита для публикации")
        clone, branch = self.clone_path(project, task), branch_name(task)
        ref = f"refs/heads/{branch}"
        bundle = self._task_bundle(project, task)
        await self._clone_git(clone, "update-ref", "--no-deref", ref, task.head_commit)
        bundle.parent.mkdir(parents=True, exist_ok=True)
        with open(bundle, "wb") as f:  # through stdout: the sandbox needs no writable path outside the clone
            await self._clone_git(clone, "bundle", "create", "-q", "-", ref, stdout=f.fileno())
        mirror = self.mirror_path(project)
        async with self._lock(project):
            await self._service_git(mirror, "fetch", "-q", "--no-tags", "--", str(bundle), f"+{ref}:{ref}")
            got = (await self._service_git(mirror, "rev-parse", "--verify", f"{ref}^{{commit}}")).out.strip()
        if got != task.head_commit:
            raise git.GitError(f"в зеркало попал {got} вместо проверенного {task.head_commit}")
        return got

    async def push_branch(self, project: Project, task: Task) -> None:
        if (problem := git.remote_url_problem(project.remote_url)) is not None:  # saved by an older version
            raise git.GitError(problem)
        ref = f"refs/heads/{branch_name(task)}"
        token = self.config.github_token()
        with git.credentials(project.remote_url, token) as env:
            await self._service_git(
                self.mirror_path(project), "push", "-q", "--", project.remote_url, f"+{ref}:{ref}",
                env=env, secrets=(token,) if token else (), timeout_s=git.NETWORK_TIMEOUT_S,
            )
