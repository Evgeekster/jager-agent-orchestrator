"""Helpers for tests that check processes are gone. They only ever signal processes the test itself
started (directly or through a fake it launched), identified by pid plus a marker in their cmdline."""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path

LEFTOVER_MARKER = "fake-claude-leftover"


def alive(pid: int) -> bool:
    """True while the process exists and is not a zombie."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def reaped(pid: int) -> bool:
    return not Path(f"/proc/{pid}").exists()


def _ours(pid: int, marker: str) -> bool:
    try:
        return marker.encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def assert_gone(pid: int, marker: str = LEFTOVER_MARKER, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not alive(pid):
            return
        time.sleep(0.05)
    if _ours(pid, marker):
        os.kill(pid, signal.SIGKILL)  # clean up the leftover this test created before failing
    raise AssertionError(f"process {pid} survived")
