"""Thin async wrapper over the git CLI: argv lists only, no shell, secrets scrubbed from errors."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

ERROR_MAX = 2000
TOKEN_ENV = "AO_GIT_TOKEN"
ASKPASS_SCRIPT = """#!/bin/sh
case "$1" in
  Username*) printf '%s' x-access-token ;;
  *) printf '%s' "$AO_GIT_TOKEN" ;;
esac
"""


class GitError(RuntimeError):
    pass


@dataclass(frozen=True)
class GitResult:
    code: int
    out: str
    err: str


def scrub(text: str, secrets: Sequence[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


@contextlib.contextmanager
def credentials(url: str, token: str | None) -> Iterator[dict[str, str]]:
    """Env for a git process talking to `url`. Only https remotes get the token, through a
    GIT_ASKPASS helper that reads it from the environment; the helper lives in a 0700 temp dir
    that is removed afterwards. The token is never in argv, a URL or a file."""
    if not token or not url.startswith("https://"):
        yield {"GIT_TERMINAL_PROMPT": "0"}
        return
    tmp = Path(tempfile.mkdtemp(prefix="ao-askpass-"))
    try:
        os.chmod(tmp, stat.S_IRWXU)
        script = tmp / "askpass.sh"
        script.write_text(ASKPASS_SCRIPT)
        os.chmod(script, stat.S_IRWXU)
        yield {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": str(script), TOKEN_ENV: token}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def run(
    argv: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    full_env: dict[str, str] | None = None,
    secrets: Sequence[str] = (),
    check: bool = True,
) -> GitResult:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env=full_env if full_env is not None else ({**os.environ, **env} if env else None),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
    except OSError as e:
        raise GitError(scrub(f"cannot run {argv[0]}: {e}", secrets)) from None
    result = GitResult(proc.returncode, out.decode(errors="replace"), err.decode(errors="replace"))
    if check and result.code != 0:
        detail = scrub(result.err.strip() or result.out.strip(), secrets)[-ERROR_MAX:]
        raise GitError(scrub(f"{' '.join(argv[:6])} failed with exit code {result.code}: {detail}", secrets))
    return result
