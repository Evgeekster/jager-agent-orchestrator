"""The `env` file with the tokens: KEY=VALUE lines, readable by its owner only."""

from __future__ import annotations

import os
import stat
from pathlib import Path

TOKENS = ("AO_GITHUB_TOKEN", "AO_TELEGRAM_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


class EnvFileError(RuntimeError):
    """The message names the file, never its content."""


def read_env_file(path: Path) -> dict[str, str]:
    """{} if there is no file. Lines that are not KEY=VALUE are ignored."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            info = os.fstat(f.fileno())
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise EnvFileError(f"файл с токенами доступен другим пользователям, выполните: chmod 600 {path}")
            text = f.read()
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise EnvFileError(f"не удалось прочитать {path}: {e.strerror}") from None
    values = {}
    for line in text.splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key.isidentifier():
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def load_tokens(path: Path) -> None:
    """Put the file's tokens into this process's environment, where Config reads them."""
    for name, value in read_env_file(path).items():
        if name in TOKENS and value:
            os.environ[name] = value
