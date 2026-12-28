"""Contract of the one module that launches every process touching a clone."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol


class SandboxError(RuntimeError):
    """The sandbox could not be set up; the step crashes, it never runs without one."""


class Profile(StrEnum):
    dev = "dev"  # clone rw, .git ro, network
    review = "review"  # clone ro, .git ro, network; REVIEW and SECURITY
    checks = "checks"  # clone rw, .git ro, network
    git = "git"  # clone rw, .git rw, no network; the service's own git commands


@dataclass(frozen=True)
class SandboxSpec:
    profile: Profile
    clone: Path
    argv: list[str]
    env: dict[str, str] = field(default_factory=dict, repr=False)  # added to the allowlist; may hold the Claude token
    ro_paths: list[Path] = field(default_factory=list)  # the project's tools, mounted read-only at the same path
    ro_binds: list[Path] = field(default_factory=list)  # git bundles only
    rw_binds: list[Path] = field(default_factory=list)  # git bundles only
    cwd: Path | None = None  # an empty directory made for the program; default: the clone


class SandboxProcess(Protocol):
    proc: asyncio.subprocess.Process

    async def terminate(self, grace_s: float) -> list[str]:
        """SIGTERM, wait up to `grace_s`, then kill everything inside; returns problems, normally none."""
        ...

    async def close(self) -> None:
        """Release everything, on every exit path. Idempotent; nothing survives it."""
        ...


# What unshare says when it has been told to kill everything inside: true of every timeout and of no use to anybody.
_NOISE = re.compile(r"unshare: sigprocmask unblock failed(?:: Invalid argument)?\n?")


def without_noise(text: str) -> str:
    return _NOISE.sub("", text)


def sandbox_failure(process: SandboxProcess) -> str | None:
    """Why the sandbox itself broke while the program ran, if it did: then the exit code blames nobody."""
    return getattr(process, "failure", None)


class Sandbox(Protocol):
    async def start(
        self, spec: SandboxSpec, *, stdin: int | None, stdout: int | None, stderr: int | None, limit: int
    ) -> SandboxProcess:
        """`stdin`/`stdout`/`stderr`/`limit` as in asyncio.create_subprocess_exec. Raises SandboxError."""
        ...
