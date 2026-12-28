"""What every `ao` command module shares: errors, output and the connection to the service."""

from __future__ import annotations

import argparse
import asyncio
import json
import unicodedata
from collections.abc import Awaitable, Callable
from typing import Any

from agent_orchestrator.api.client import ApiClient, ProtocolMismatch
from agent_orchestrator.launcher import ensure_running
from agent_orchestrator.paths import Paths


class CliError(Exception):
    """User-facing failure; printed to stderr, exit code 1."""


class _Visible(dict):
    """str.translate table: controls, invisible and reordering characters become `<U+XXXX>`, the rest stays."""

    def __missing__(self, code: int) -> str:
        char = chr(code)
        hidden = char not in "\t\n" and unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp")
        self[code] = f"<U+{code:04X}>" if hidden else char
        return self[code]


_VISIBLE = _Visible()


def plain(text: str) -> str:
    """Agent-made text that can neither drive the terminal nor hide or reorder a part of itself."""
    return text.translate(_VISIBLE)


def one_line(value: Any) -> str:
    """For a table cell or a heading: a newline in it could fake a row."""
    return plain(str(value)).replace("\n", " ").replace("\t", " ")


def table(headers: list[str], rows: list[list[Any]]) -> str:
    cells = [[one_line(c) if c is not None else "-" for c in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in cells)) if cells else len(h) for i, h in enumerate(headers)]
    lines = ["  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip()]
    lines += ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in cells]
    return "\n".join(lines)


def indent(text: str, prefix: str = "    ") -> str:
    return "\n".join(prefix + ln for ln in plain(text).split("\n"))


def to_json(value: Any, **kw: Any) -> str:
    """ASCII only: escapes whatever a terminal could act on (json leaves DEL alone)."""
    return json.dumps(value, ensure_ascii=True, **kw).replace("\x7f", "\\u007f")


def emit(args: argparse.Namespace, result: Any, text: str) -> None:
    print(to_json(result, indent=2) if args.json else plain(text))


def call_service(args: argparse.Namespace, body: Callable[[ApiClient], Awaitable[int]]) -> int:
    """Run `body` with a client connected to `args.socket`; its result is the exit code.

    Starts the service first, unless the user named a socket. Raises CliError or LaunchError."""

    async def run() -> int:
        if getattr(args, "autostart", False):
            args.socket = str(await ensure_running(Paths.from_env()))
        client = ApiClient(args.socket)
        try:
            await client.connect()
        except OSError as exc:
            raise CliError(f"служба недоступна (сокет {args.socket}): {exc.strerror or exc}") from exc
        except ProtocolMismatch as exc:
            raise CliError(f"служба другой версии, выполните `ao service stop` и повторите: {exc}") from exc
        try:
            return await body(client)
        finally:
            await client.close()

    return asyncio.run(run())
