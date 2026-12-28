"""Where the service keeps its files; every component takes locations from here."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

APP_DIR = "agent-orchestrator"
SOCKET_PATH_MAX = 107  # bytes, a limit of the kernel


def socket_problem(path: Path) -> str | None:
    size = len(os.fsencode(path))
    if size <= SOCKET_PATH_MAX:
        return None
    return (f"путь к сокету слишком длинный ({size} байт, можно {SOCKET_PATH_MAX}): {path}. "
            "Укажите короткий socket_path в config.toml или задайте XDG_RUNTIME_DIR")


@dataclass(frozen=True)
class Paths:
    config_file: Path
    env_file: Path
    state_dir: Path
    db: Path
    mirrors: Path
    clones: Path
    log_file: Path
    lock_file: Path
    socket: Path

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Paths:
        """XDG base directories; relative values are ignored, as the XDG specification requires.

        Without XDG_RUNTIME_DIR the socket goes to `<state_dir>/run`, which only the owner can enter
        (never to /tmp, where another user could take the name first).
        """

        def base(variable: str, default: str) -> Path:
            value = Path(env.get(variable, ""))
            if value.is_absolute():
                return value
            home = Path(env.get("HOME", ""))
            if not home.is_absolute():
                raise RuntimeError(f"не задан HOME или {variable}: непонятно, где хранить файлы")
            return home / default

        config = base("XDG_CONFIG_HOME", ".config") / APP_DIR
        state = base("XDG_STATE_HOME", ".local/state") / APP_DIR
        runtime = Path(env.get("XDG_RUNTIME_DIR", ""))
        return cls(
            config_file=config / "config.toml",
            env_file=config / "env",
            state_dir=state,
            db=state / "state.db",
            mirrors=state / "mirrors",
            clones=state / "clones",
            log_file=state / "service.log",
            lock_file=state / "service.lock",
            socket=(runtime / APP_DIR if runtime.is_absolute() else state / "run") / "api.sock",
        )
