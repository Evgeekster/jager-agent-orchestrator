"""Thin async wrapper over the git CLI: argv lists only, no shell, secrets scrubbed from errors."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import signal
import stat
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

ERROR_MAX = 2000
STOP_GRACE_S = 2.0
TOKEN_ENV = "AO_GIT_TOKEN"
ASKPASS_SCRIPT = """#!/bin/sh
case "$1" in
  Username*) printf '%s' x-access-token ;;
  *) printf '%s' "$AO_GIT_TOKEN" ;;
esac
"""


GITHUB_HTTPS = "https://github.com/"
_HOST = r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?"
_USER = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_PATH = r"[^\s@][^\s]*"
_REMOTE_FORMS = (
    re.compile(rf"https://{_HOST}(?::\d+)?/{_PATH}"),  # no userinfo: credentials never live in the URL
    re.compile(rf"ssh://(?:{_USER}@)?{_HOST}(?::\d+)?/\S+"),
    re.compile(rf"{_USER}@{_HOST}:[^\s-]\S*"),  # scp-like git@host:path
    re.compile(r"/\S*"),  # absolute filesystem path
)


def remote_url_problem(url: str) -> str | None:
    """Why `url` is not an acceptable project remote, or None. Accepted: https://host/..., ssh://...,
    user@host:path, or an absolute path; never anything git could read as an option."""
    if not url or url.startswith("-") or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        return "remote_url пуст, начинается с '-' или содержит пробелы/управляющие символы"
    if not any(form.fullmatch(url) for form in _REMOTE_FORMS):
        return "remote_url должен быть https://хост/путь (без логина/пароля), ssh://..., git@хост:путь или абсолютным путём"
    return None


class GitError(RuntimeError):
    pass


@dataclass(frozen=True)
class GitResult:
    code: int
    out: str
    err: str


_URL_USERINFO = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")


def scrub(text: str, secrets: Sequence[str]) -> str:
    """Remove secrets and any URL userinfo (user:password@) from `text`."""
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return _URL_USERINFO.sub(r"\1***@", text)


@contextlib.contextmanager
def credentials(url: str, token: str | None) -> Iterator[dict[str, str]]:
    """Env for a git process talking to `url`. Only https://github.com/ remotes get the token, through a
    GIT_ASKPASS helper that reads it from the environment; the helper lives in a 0700 temp dir
    that is removed afterwards. The token is never in argv, a URL or a file."""
    if not token or not url.startswith(GITHUB_HTTPS):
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


async def _stop(proc: asyncio.subprocess.Process) -> None:
    """SIGTERM first (sudo relays it to the command under run_as; it cannot relay SIGKILL), then SIGKILL."""
    for sig, grace in ((signal.SIGTERM, STOP_GRACE_S), (signal.SIGKILL, None)):
        if proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.send_signal(sig)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=grace)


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
        try:
            out, err = await proc.communicate()
        except BaseException:  # cancelled: never leave the child (and its transport) running or unreaped
            await _stop(proc)
            raise
    except OSError as e:
        raise GitError(scrub(f"cannot run {argv[0]}: {e}", secrets)) from None
    result = GitResult(proc.returncode, out.decode(errors="replace"), err.decode(errors="replace"))
    if check and result.code != 0:
        detail = scrub(result.err.strip() or result.out.strip(), secrets)[-ERROR_MAX:]
        raise GitError(scrub(f"{' '.join(argv[:6])} failed with exit code {result.code}: {detail}", secrets))
    return result
