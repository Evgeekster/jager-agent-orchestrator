"""Service configuration. Secrets come from the environment, never from fields."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt key (e.g. run_as) must fail, not be ignored

    db_path: Path
    socket_path: Path
    clone_root: Path
    mirror_root: Path
    run_as: list[str] = Field(default_factory=list)
    claude_bin: str = "claude"
    git_bin: str = "git"
    log_cap_bytes: int = 5 * 1024 * 1024
    log_retention_days: int = 30
    client_queue_max: int = 1000
    poll_interval_s: float = 1.0
    # TEST-ONLY: githost = "fake-file" records PRs as JSON in fake_githost_path instead of calling GitHub.
    # Never set it in production; the default is the real GitHub host.
    githost: Literal["github", "fake-file"] = "github"
    fake_githost_path: Path | None = None

    @model_validator(mode="after")
    def _fake_githost_needs_path(self) -> Config:
        if self.githost == "fake-file" and self.fake_githost_path is None:
            raise ValueError('githost = "fake-file" requires fake_githost_path')
        return self

    @classmethod
    def load(cls, path: str | Path) -> Config:
        with open(path, "rb") as f:
            return cls(**tomllib.load(f))

    @classmethod
    def production_defaults(cls) -> Config:
        return cls(
            db_path=Path("/var/lib/agent-orchestrator/state.db"),
            socket_path=Path("/run/agent-orchestrator/api.sock"),
            clone_root=Path("/home/agent/clones"),
            mirror_root=Path("/var/lib/agent-orchestrator/mirrors"),
            run_as=["sudo", "-n", "-u", "agent"],
        )

    def github_token(self) -> str | None:
        return os.environ.get("AO_GITHUB_TOKEN")

    def telegram_token(self) -> str | None:
        return os.environ.get("AO_TELEGRAM_TOKEN")
