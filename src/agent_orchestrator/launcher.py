"""Starts the background service on demand. Contract only: the implementation belongs to the core stream."""

from __future__ import annotations

from pathlib import Path

from agent_orchestrator.paths import Paths


class LaunchError(RuntimeError):
    """The service did not come up; `log_tail` is the end of its log, for the user."""

    def __init__(self, message: str, log_tail: str = "") -> None:
        super().__init__(message)
        self.log_tail = log_tail


async def ensure_running(paths: Paths, timeout_s: float = 10) -> Path:
    """Return the socket of a service that answers, starting one if needed. Raises LaunchError."""
    raise NotImplementedError("the service launcher is not implemented yet")
