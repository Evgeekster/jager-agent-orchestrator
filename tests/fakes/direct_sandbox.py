"""Sandbox without any isolation, for unit tests. Must never be importable from src/."""
from __future__ import annotations

import asyncio
import contextlib
import os
import signal

from agent_orchestrator.sandbox.base import SandboxError, SandboxProcess, SandboxSpec

SERVICE_SECRETS = ("AO_GITHUB_TOKEN", "AO_TELEGRAM_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


class DirectProcess:
    """Kills the child's process group only: unlike the real sandbox, a setsid'ed grandchild escapes."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        self._closed = False

    def _signal(self, sig: signal.Signals) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.proc.pid, sig)  # start_new_session made the child its own group leader

    async def terminate(self, grace_s: float) -> list[str]:
        if not self._closed:
            self._signal(signal.SIGTERM)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.proc.wait(), grace_s)
        await self.close()
        return []

    async def close(self) -> None:
        if self._closed:  # the pid may already belong to somebody else
            return
        self._closed = True
        self._signal(signal.SIGKILL)
        await self.proc.wait()


class DirectSandbox:
    """Runs argv in the clone. The host environment is inherited (FAKE_CLAUDE_* must reach the fake) minus
    the service's tokens, then spec.env is added. Profiles, ro_paths and binds are not enforced.
    `specs` records what was asked for."""

    def __init__(self) -> None:
        self.specs: list[SandboxSpec] = []

    async def start(
        self, spec: SandboxSpec, *, stdin: int | None, stdout: int | None, stderr: int | None, limit: int
    ) -> SandboxProcess:
        self.specs.append(spec)
        env = {k: v for k, v in os.environ.items() if k not in SERVICE_SECRETS}
        try:
            proc = await asyncio.create_subprocess_exec(
                *spec.argv, cwd=spec.clone, env={**env, **spec.env}, stdin=stdin, stdout=stdout, stderr=stderr,
                limit=limit, start_new_session=True,
            )
        except OSError as e:
            raise SandboxError(f"не удалось запустить {spec.argv[0]}: {e}") from e
        return DirectProcess(proc)
