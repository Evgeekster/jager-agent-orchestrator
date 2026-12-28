"""`agent-orchestrator serve|check-config --config <path>`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import signal
import sys
from pathlib import Path

from pydantic import ValidationError

from agent_orchestrator.models import Config

from .service import Service


def _load(path: str) -> Config:
    return Config.load(path)


def check_config(path: str) -> int:
    try:
        config = _load(path)
    except (OSError, ValueError, ValidationError) as e:  # TOMLDecodeError is a ValueError
        print(f"конфиг не загружен: {e}", file=sys.stderr)
        return 1
    problems = [
        f"не найден исполняемый файл {name}: {value}"
        for name, value in (("claude_bin", config.claude_bin), ("git_bin", config.git_bin))
        if shutil.which(value) is None
    ]
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    if not config.run_as:
        print(
            "ВНИМАНИЕ: run_as пуст — агенты и проверки будут работать от пользователя оркестратора",
            file=sys.stderr,
        )
    print("OK")
    print(f"  db: {config.db_path}\n  socket: {config.socket_path}")
    print(f"  clones: {config.clone_root}\n  mirrors: {config.mirror_root}")
    print(f"  run_as: {' '.join(config.run_as) or '(нет)'}")
    print(f"  токен GitHub: {'задан' if config.github_token() else 'НЕ задан (PUBLISH будет падать)'}")
    print(f"  токен Telegram: {'задан' if config.telegram_token() else 'не задан (уведомлений не будет)'}")
    return 0


async def _serve(config: Config) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    service = Service(config)
    try:
        await service.run(stop)
    finally:
        service.close()


def serve(path: str) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines carry request URLs (Telegram token)
    try:
        config = _load(path)
    except (OSError, ValueError, ValidationError) as e:
        print(f"конфиг не загружен: {e}", file=sys.stderr)
        return 1
    for d in (config.db_path.parent, config.mirror_root):  # clone_root belongs to the agent user
        Path(d).mkdir(parents=True, exist_ok=True)
    asyncio.run(_serve(config))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-orchestrator")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "check-config"):
        sub.add_parser(name).add_argument("--config", required=True)
    args = parser.parse_args(argv)
    return serve(args.config) if args.command == "serve" else check_config(args.config)


if __name__ == "__main__":
    sys.exit(main())
