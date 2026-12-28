"""`agent-orchestrator serve|check-config [--config <path>]`."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import logging
import os
import shutil
import signal
import sqlite3
import sys
import threading
from pathlib import Path

from agent_orchestrator.db.migrations import SchemaError
from agent_orchestrator.launcher import EXIT_LOCKED, config_problem
from agent_orchestrator.models import Config
from agent_orchestrator.paths import Paths, socket_problem
from agent_orchestrator.sandbox.runner import missing_programs
from agent_orchestrator.security.redact import RedactingFormatter, Redactor

from .env_file import EnvFileError, load_tokens
from .service import Service

log = logging.getLogger(__name__)

STOP_DEADLINE_S = 30.0  # for the whole shutdown; then the process ends itself and with it lock and sandboxes


def _load(path: str | None) -> tuple[Config, Path]:
    """The configuration and its `env` file. Without --config a missing file means the defaults."""
    if path is not None:
        return Config.load(path), Path(path).absolute().parent / "env"
    paths = Paths.from_env()
    try:
        return Config.load(paths.config_file, paths), paths.env_file
    except FileNotFoundError:
        return Config.with_defaults(paths), paths.env_file


def check_config(path: str | None) -> int:
    try:
        config, env_file = _load(path)
        load_tokens(env_file)
    except (OSError, ValueError) as e:
        print(f"конфиг не загружен: {config_problem(e)}", file=sys.stderr)
        return 1
    except EnvFileError as e:
        print(e, file=sys.stderr)
        return 1
    problems = [
        f"не найден исполняемый файл {name}: {value}"
        for name, value in (("claude_bin", config.claude_bin), ("git_bin", config.git_bin))
        if shutil.which(value) is None
    ] + [f"не найдена программа песочницы: {name}" for name in missing_programs()]
    problems += [x for x in [socket_problem(config.socket_path)] if x]
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print("OK")
    print(f"  db: {config.db_path}\n  socket: {config.socket_path}")
    print(f"  clones: {config.clone_root}\n  mirrors: {config.mirror_root}")
    print(f"  токен Claude: {'задан' if config.claude_token() else 'НЕ задан (агенты не смогут работать)'}")
    print(f"  токен GitHub: {'задан' if config.github_token() else 'НЕ задан (задачи не начнутся)'}")
    print(f"  токен Telegram: {'задан' if config.telegram_token() else 'не задан (уведомлений не будет)'}")
    return 0


def _lock(path: Path) -> int | None:
    """The descriptor holding the single-instance lock, or None if somebody else has it. The kernel releases
    it when this process ends, however it ends; children do not inherit it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


def _give_up() -> None:
    log.error("shutdown took longer than %s s, leaving at once", STOP_DEADLINE_S)
    os._exit(1)


async def _serve(config: Config, env_file: Path) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async def bound_shutdown() -> None:
        await stop.wait()
        watchdog = threading.Timer(STOP_DEADLINE_S, _give_up)  # a thread: it works even if the loop is stuck
        watchdog.daemon = True
        watchdog.start()

    guard = asyncio.create_task(bound_shutdown())
    service = Service(config, env_file=env_file)
    try:
        await service.run(stop)
    finally:
        stop.set()
        await guard
        service.close()


def _startup_problem(error: Exception, config: Config) -> str:
    if isinstance(error, sqlite3.OperationalError):
        return f"база {config.db_path} не открывается: {error}"
    if isinstance(error, sqlite3.DatabaseError):
        return (f"файл базы {config.db_path} повреждён: {error}. Переместите его в другое место, и сервис начнёт "
                "с пустой базой; проекты и история останутся в старом файле")
    if isinstance(error, OSError):
        return f"сервис не запустился: {error.strerror or error}" + (f": {error.filename}" if error.filename else "")
    return f"сервис не запустился: {error}"


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)  # umask 077


def serve(path: str | None) -> int:
    os.umask(0o077)
    try:
        config, env_file = _load(path)
        load_tokens(env_file)
    except (OSError, ValueError) as e:
        print(f"конфиг не загружен: {config_problem(e)}", file=sys.stderr)
        return 1
    except (EnvFileError, RuntimeError) as e:
        print(e, file=sys.stderr)
        return 1
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter(Redactor(config.tokens()), "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines carry request URLs (Telegram token)
    if (problem := socket_problem(config.socket_path)) is not None:
        print(problem, file=sys.stderr)
        return 1
    try:
        for d in (config.db_path.parent, config.mirror_root, config.clone_root, config.socket_path.parent):
            _private_dir(d)
        if path is None:  # our own directories, whoever made them; with --config they may be anybody's
            paths = Paths.from_env()
            for d in (paths.state_dir, paths.socket.parent):
                if d.is_dir():
                    d.chmod(0o700)
        lock = _lock(config.db_path.parent / "service.lock")  # before the database and the socket are touched
        if lock is None:
            print("сервис уже запущен", file=sys.stderr)
            return EXIT_LOCKED
        asyncio.run(_serve(config, env_file))
    except (OSError, sqlite3.DatabaseError, SchemaError) as e:  # something for the user to put right
        print(_startup_problem(e, config), file=sys.stderr)
        return 1
    except Exception:  # through the log: the default traceback would not be redacted
        log.exception("the service failed")
        return 1
    return 0  # the lock goes with the process


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-orchestrator")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "check-config"):
        sub.add_parser(name).add_argument("--config", help="по умолчанию ~/.config/agent-orchestrator/config.toml")
    args = parser.parse_args(argv)
    return serve(args.config) if args.command == "serve" else check_config(args.config)


if __name__ == "__main__":
    sys.exit(main())
