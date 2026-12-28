"""`ao history`, `ao commit ...`, `ao errors ...`. No commands yet: the owning stream adds them in `register`."""

from __future__ import annotations

import argparse


def register(subparsers: argparse._SubParsersAction) -> None:
    """Add commands; each one calls `set_defaults(handler=...)` with `handler(args) -> exit code`."""
