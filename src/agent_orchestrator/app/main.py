"""Starts the desktop app."""

from __future__ import annotations

import signal
import sys
from functools import partial
from pathlib import Path

from PySide6.QtCore import QLibraryInfo, QTimer, QTranslator, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication

from agent_orchestrator.launcher import ensure_running
from agent_orchestrator.paths import Paths

from .bridge import Bridge
from .main_window import MainWindow
from .session import Launch, Session
from .store import Store
from .text import safe_pr_url


def open_url(url: str) -> None:
    """The only place that opens anything outside the window."""
    if (safe := safe_pr_url(url)) is not None:
        QDesktopServices.openUrl(QUrl(safe, QUrl.ParsingMode.StrictMode))


def run(paths: Paths, socket: Path | None = None, launch: Launch = ensure_running) -> int:
    """`socket`: connect only there and never start a service."""
    app = QApplication.instance() or QApplication(sys.argv[:1])
    assert isinstance(app, QApplication)
    app.setApplicationName("agent-orchestrator")
    app.setApplicationDisplayName("Agent Orchestrator")
    app.setDesktopFileName("agent-orchestrator")
    russian = QTranslator(app)
    if russian.load("qtbase_ru", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(russian)
    bridge = Bridge(partial(Session, paths, socket=socket, launch=launch))
    bridge.start()
    try:
        window = MainWindow(Store(bridge), open_url)
        window.show()
        signal.signal(signal.SIGINT, lambda *_: app.quit())
        tick = QTimer()  # lets Python see Ctrl+C while Qt waits for events
        tick.timeout.connect(lambda: None)
        tick.start(500)
        return app.exec()
    finally:
        bridge.close()
