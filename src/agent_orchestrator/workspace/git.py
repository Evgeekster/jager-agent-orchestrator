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
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

ERROR_MAX = 2000
STOP_GRACE_S = 2.0
TIMEOUT_S = 600.0  # no git command of ours takes that long unless something is wrong
NETWORK_TIMEOUT_S = 3600.0  # an interrupted fetch starts from the beginning, and a repository may be large
TOKEN_ENV = "AO_GIT_TOKEN"
ASKPASS_SCRIPT = """#!/bin/sh
case "$1" in
  Username*) printf '%s' x-access-token ;;
  *) printf '%s' "$AO_GIT_TOKEN" ;;
esac
"""


GITHUB_HTTPS = "https://github.com/"
_GITHUB_REMOTE = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SSH_GITHUB = re.compile(r"(?:ssh://(?:[^@/\s]+@)?github\.com(?::\d+)?/|(?:[^@/\s]+@)?github\.com:)(\S+)")
_LOCAL_PATH = re.compile(r"/\S*")

# No configuration but the repository's own, which the service writes and the agent cannot.
CLEAN_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ATTR_NOSYSTEM": "1",
    "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0",
}
HARDENED = ("-c", "core.quotePath=false", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "gc.auto=0", "-c", "maintenance.auto=false")
_HOST_ENV = ("PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO", "http_proxy", "https_proxy", "no_proxy",
             "all_proxy", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY")


def host_env() -> dict[str, str]:
    """For the service's own git outside the sandbox (mirror, fetch, push). Without the author's HOME there is no
    ~/.netrc, credential helper or `insteadOf` that could swap https for his ssh keys."""
    env = {k: os.environ[k] for k in _HOST_ENV if k in os.environ}
    return {**env, "HOME": "/nonexistent", "LANG": "C.UTF-8", "GIT_ALLOW_PROTOCOL": "https:file", **CLEAN_ENV}


def remote_url_problem(url: str) -> str | None:
    """Why `url` is not an acceptable project remote, or None. Accepted: https://github.com/owner/repo and an
    absolute path; never anything git could read as an option."""
    if not url or url.startswith("-") or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        return "remote_url пуст, начинается с '-' или содержит пробелы/управляющие символы"
    if _GITHUB_REMOTE.fullmatch(url) or _LOCAL_PATH.fullmatch(url):
        return None
    if (ssh := _SSH_GITHUB.fullmatch(url)) and _GITHUB_REMOTE.fullmatch(f"{GITHUB_HTTPS}{ssh[1]}"):
        return f"SSH-адрес отправлял бы ветки вашими личными ключами; укажите remote_url {GITHUB_HTTPS}{ssh[1]}"
    return "remote_url должен быть https://github.com/владелец/репозиторий (без логина и пароля) или абсолютным путём"


class GitError(RuntimeError):
    offline = False


class GitOffline(GitError):
    """The remote cannot be reached: worth another try later."""

    offline = True


_UNREACHABLE = re.compile(
    r"unable to access '[^']*': (?:Could not resolve|Couldn't connect|Failed to connect|Connection (?:timed out|refused)|"
    r"Operation timed out|Network is unreachable|No route to host|Recv failure|SSL connection timeout)"
)


_NO_ACCESS = re.compile(
    r"could not read (?:Username|Password)|Authentication failed|Repository not found|"
    r"The requested URL returned error: 40[134]|Write access to repository not granted"
)


def too_slow(argv: Sequence[str], timeout_s: float) -> GitError:
    return GitError(f"{shown(argv)}: остановлена, не закончила за {timeout_s:g} с")


def shown(argv: Sequence[str]) -> str:
    """The command as an error names it: without the options that every call has."""
    words, rest = [argv[0].rpartition("/")[2]], list(argv[1:])
    while len(rest) > 1 and rest[0] in ("-c", "-C"):
        del rest[:2]
    return " ".join([*words, *rest[:5]])


@dataclass(frozen=True)
class GitResult:
    code: int
    out: str  # a byte that is no UTF-8 becomes \\xNN: two names must never look the same
    err: str
    raw: bytes = b""  # `out` before decoding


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
    """SIGTERM, a short grace, SIGKILL."""
    for sig, grace in ((signal.SIGTERM, STOP_GRACE_S), (signal.SIGKILL, None)):
        if proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.send_signal(sig)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=grace)


def result_of(
    argv: Sequence[str], code: int, out: bytes | None, err: bytes | None, *, secrets: Sequence[str] = (),
    check: bool = True, redact: Callable[[str], str] = lambda text: text,
) -> GitResult:
    """Decode what a finished git process said; with `check` a non-zero exit code raises GitError."""
    result = GitResult(code, (out or b"").decode(errors="backslashreplace"), (err or b"").decode(errors="backslashreplace"), out or b"")
    if check and result.code != 0:
        detail = redact(scrub(result.err.strip() or result.out.strip(), secrets))[-ERROR_MAX:]
        raise GitError(redact(scrub(f"{shown(argv)} failed with exit code {result.code}: {detail}", secrets)))
    return result


async def run(
    argv: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    secrets: Sequence[str] = (),
    check: bool = True,
    redact: Callable[[str], str] = lambda text: text,
    timeout_s: float = TIMEOUT_S,
) -> GitResult:
    """Run a service-side command outside the sandbox: never on a clone."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env={**host_env(), **(env or {})},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(timeout_s):
                out, err = await proc.communicate()
        except TimeoutError:
            await _stop(proc)
            raise GitError(redact(scrub(str(too_slow(argv, timeout_s)), secrets))) from None
        except BaseException:  # cancelled: never leave the child (and its transport) running or unreaped
            await _stop(proc)
            raise
    except OSError as e:
        raise GitError(scrub(f"cannot run {argv[0]}: {e}", secrets)) from None
    try:
        return result_of(argv, proc.returncode, out, err, secrets=secrets, check=check, redact=redact)
    except GitError as e:
        said = (err or b"").decode(errors="replace")
        if _UNREACHABLE.search(said):
            raise GitOffline(f"нет связи с удалённым репозиторием: {e}") from None
        if _NO_ACCESS.search(said):
            raise GitError(
                "нет доступа к удалённому репозиторию: проверьте remote_url проекта и то, что токен AO_GITHUB_TOKEN "
                f"не истёк и открывает этот репозиторий на чтение и запись ({e})"
            ) from None
        raise
