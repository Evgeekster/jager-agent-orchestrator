from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, Field

from agent_orchestrator.models import AgentSnapshot, AttemptEventIn, LogStream


class RunRequest(BaseModel):
    snapshot: AgentSnapshot
    prompt: str
    cwd: Path
    json_schema: dict | None = None
    ro_paths: list[Path] = Field(default_factory=list)  # the project's sandbox_ro_paths
    extra_env: dict[str, str] = Field(default_factory=dict)


class RunResult(BaseModel):
    exit_code: int | None
    result_text: str = ""
    structured: dict | None = None
    cost_usd: float = 0.0
    timed_out: bool = False
    error: str | None = None


LineCallback = Callable[[LogStream, str], Awaitable[None]]
EventCallback = Callable[[AttemptEventIn], Awaitable[None]]


class AgentRunner(Protocol):
    async def run(
        self, request: RunRequest, on_line: LineCallback, on_event: EventCallback | None = None
    ) -> RunResult: ...
