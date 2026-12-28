"""Service configuration. Secrets come from the environment, never from fields."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, model_validator

from agent_orchestrator.paths import Paths


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt key must fail, not be ignored

    db_path: Path
    socket_path: Path
    clone_root: Path
    mirror_root: Path
    claude_bin: str = "claude"
    git_bin: str = "git"
    log_cap_bytes: int = 5 * 1024 * 1024
    log_retention_days: int = 30
    client_queue_max: int = 1000
    poll_interval_s: float = 1.0
    review_max_bytes: int = 300_000  # a larger diff is not given to a reviewer: the task goes back to DEV once, then stops
    # TEST-ONLY: githost = "fake-file" records PRs as JSON in fake_githost_path instead of calling GitHub.
    # Never set it in production; the default is the real GitHub host.
    githost: Literal["github", "fake-file"] = "github"
    fake_githost_path: Path | None = None

    @model_validator(mode="after")
    def _fake_githost_needs_path(self) -> Config:
        if self.githost == "fake-file" and self.fake_githost_path is None:
            raise ValueError('githost = "fake-file" requires fake_githost_path')
        return self

    @model_validator(mode="before")
    @classmethod
    def _no_run_as(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and "run_as" in data:
            raise ValueError(
                "run_as больше не поддерживается: агенты работают в песочнице от вашего пользователя, "
                "удалите эту строку из конфига. Удалите и старые db_path, socket_path, clone_root, mirror_root: "
                "они указывают на системные каталоги, новые выбираются сами. Старая база останется на прежнем месте: "
                "чтобы сохранить проекты и историю, скопируйте её до первого запуска, как описано в deploy/README.md"
            )
        return data

    @classmethod
    def load(cls, path: str | Path, paths: Paths | None = None) -> Config:
        """Locations missing from the file come from `paths` (default: the XDG directories)."""
        with open(path, "rb") as f:
            return cls.with_defaults(paths, tomllib.load(f))

    @classmethod
    def with_defaults(cls, paths: Paths | None = None, data: Mapping[str, Any] = MappingProxyType({})) -> Config:
        p = paths or Paths.from_env()
        return cls(**{"db_path": p.db, "socket_path": p.socket, "clone_root": p.clones, "mirror_root": p.mirrors, **data})

    def github_token(self) -> str | None:
        return os.environ.get("AO_GITHUB_TOKEN") or None

    def telegram_token(self) -> str | None:
        return os.environ.get("AO_TELEGRAM_TOKEN") or None

    def tokens(self) -> list[str]:
        return [t for t in (self.github_token(), self.telegram_token(), self.claude_token()) if t]

    def claude_token(self) -> str | None:
        return os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or None
