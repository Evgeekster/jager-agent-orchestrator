"""Starts the background service on demand."""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket as sockets
import struct
import subprocess
import sys
import time
from pathlib import Path

from pydantic import ValidationError

from agent_orchestrator.models import Config
from agent_orchestrator.paths import Paths, socket_problem

EXIT_LOCKED = 3  # `serve` found another instance holding the lock
POLL_S = 0.05
RESTART_S = 0.3  # the instance holding the lock may be on its way out: try again
HELLO_TIMEOUT_S = 2.0
LOG_MAX = 5 * 1024 * 1024  # the log is moved aside at the next start beyond this size
TAIL_LINES = 20
_children: list[subprocess.Popen] = []  # kept to be reaped; the service outlives us on purpose


class LaunchError(RuntimeError):
    """The service did not come up; `log_tail` is the end of its log, for the user."""

    def __init__(self, message: str, log_tail: str = "") -> None:
        super().__init__(message)
        self.log_tail = log_tail


def service_socket(paths: Paths) -> Path:
    """Where the service of `paths` listens: its config may say otherwise."""
    try:
        socket = Config.load(paths.config_file, paths).socket_path
    except FileNotFoundError:
        socket = paths.socket
    except (OSError, ValueError) as e:  # ValidationError and TOMLDecodeError are ValueErrors
        raise LaunchError(f"конфиг {paths.config_file} не загружен: {config_problem(e)}") from None
    if (problem := socket_problem(socket)) is not None:
        raise LaunchError(problem)
    return socket


def config_problem(error: Exception) -> str:
    if isinstance(error, ValidationError):
        return "; ".join(f"{'.'.join(map(str, x['loc'])) or 'конфиг'}: {x['msg']}" for x in error.errors())
    return str(error)


async def answers(socket: Path) -> bool:
    """Something speaks our protocol's first line there. Its version does not matter: a service of another
    version is running too, and the client that connects will say so."""
    try:
        async with asyncio.timeout(HELLO_TIMEOUT_S):
            reader, writer = await asyncio.open_unix_connection(str(socket))
            try:
                return b'"hello"' in await reader.readline()
            finally:
                writer.close()
    except (OSError, ValueError, TimeoutError):
        return False


def _listener(socket: Path) -> int | None:
    """Pid of the process listening there."""
    try:
        with sockets.socket(sockets.AF_UNIX) as s:
            s.connect(str(socket))
            return struct.unpack("3i", s.getsockopt(sockets.SOL_SOCKET, sockets.SO_PEERCRED, 12))[0]
    except OSError:
        return None


def _drop_loser(child: subprocess.Popen, socket: Path) -> None:
    """Somebody else's service answers. Ours may still be starting: once the other one stops, it would take the
    lock and bring back a service the user has just stopped."""
    if child.poll() is None and _listener(socket) not in (None, child.pid):
        child.terminate()


def _environment(paths: Paths) -> dict[str, str]:
    """The service finds its files by the same variables, so it must see the ones `paths` came from."""
    env = {k: v for k, v in os.environ.items() if k not in ("AO_SOCKET", "XDG_RUNTIME_DIR")}
    env["XDG_CONFIG_HOME"] = str(paths.config_file.parent.parent)
    env["XDG_STATE_HOME"] = str(paths.state_dir.parent)
    if paths.socket.parent != paths.state_dir / "run":
        env["XDG_RUNTIME_DIR"] = str(paths.socket.parent.parent)
    if Paths.from_env(env) != paths:
        raise LaunchError("пути сервиса не соответствуют каталогам XDG")
    return env


def _open_log(paths: Paths) -> tuple[int, int]:
    """(descriptor, size): what this start adds begins at `size`."""
    paths.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(FileNotFoundError):
        if paths.log_file.stat().st_size > LOG_MAX:
            paths.log_file.replace(paths.log_file.with_suffix(".log.1"))
    fd = os.open(paths.log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600)
    return fd, os.fstat(fd).st_size


def _spawn(paths: Paths) -> tuple[subprocess.Popen, int]:
    _children[:] = [c for c in _children if c.poll() is None]
    env = _environment(paths)
    try:
        log, start = _open_log(paths)
        try:
            child = subprocess.Popen(
                [sys.executable, "-m", "agent_orchestrator.service", "serve"], env=env, cwd="/",
                start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            )
        finally:
            os.close(log)
    except OSError as e:
        raise LaunchError(f"сервис не запустился: {e}") from None
    _children.append(child)
    return child, start


def _tail(paths: Paths, start: int) -> str:
    try:
        with open(paths.log_file, "rb") as f:
            f.seek(max(start, os.fstat(f.fileno()).st_size - 64 * 1024))
            return "\n".join(f.read().decode(errors="replace").splitlines()[-TAIL_LINES:])
    except OSError:
        return ""


async def ensure_running(paths: Paths, timeout_s: float = 10) -> Path:
    """Return the socket of a service that answers, starting one if needed. Raises LaunchError."""
    socket = service_socket(paths)
    if await answers(socket):
        return socket
    deadline = time.monotonic() + timeout_s
    child, start = _spawn(paths)
    respawn_at: float | None = None
    while time.monotonic() < deadline:
        if await answers(socket):
            _drop_loser(child, socket)
            return socket
        code = child.poll()
        if code is not None:
            if code != EXIT_LOCKED:
                raise LaunchError(f"сервис завершился с кодом {code}, журнал: {paths.log_file}", _tail(paths, start))
            now = time.monotonic()
            if respawn_at is None:
                respawn_at = now + RESTART_S
            elif now >= respawn_at:
                (child, start), respawn_at = _spawn(paths), None
        await asyncio.sleep(POLL_S)
    raise LaunchError(f"сервис не ответил за {timeout_s:g} с, журнал: {paths.log_file}", _tail(paths, start))
