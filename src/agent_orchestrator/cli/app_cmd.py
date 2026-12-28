"""`ao app`: the desktop window. PySide6 is an optional extra, so it is imported only here and only on demand."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from agent_orchestrator.cli.common import CliError
from agent_orchestrator.paths import Paths

INSTALL_HINT = "приложению нужен PySide6, а он не установлен. Установите его: uv sync --extra app"


def register(subparsers: argparse._SubParsersAction) -> None:
    """Add commands; each one calls `set_defaults(handler=...)` with `handler(args) -> exit code`."""
    subparsers.add_parser("app", help="открыть окно приложения").set_defaults(handler=open_app)


def explicit_socket(socket: str) -> Path | None:
    """The socket the user named (`--socket`, AO_SOCKET), or None: use the default one and start the service."""
    from agent_orchestrator.cli.main import default_socket  # main imports this module

    return Path(socket) if os.environ.get("AO_SOCKET") or socket != default_socket() else None


def open_app(args: argparse.Namespace) -> int:
    try:
        from agent_orchestrator.app.main import run
    except ModuleNotFoundError as exc:
        if (exc.name or "").split(".")[0] not in ("PySide6", "shiboken6"):
            raise
        raise CliError(INSTALL_HINT) from exc
    except ImportError as exc:  # installed, but a system library is missing
        raise CliError(f"PySide6 не загрузился: {exc}") from exc
    if sys.platform.startswith("linux") and not any(
            os.environ.get(x) for x in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM")):
        raise CliError("нет графического сеанса: запустите `ao app` на рабочем столе")
    return run(Paths.from_env(), explicit_socket(args.socket))
