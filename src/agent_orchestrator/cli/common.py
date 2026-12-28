"""What every `ao` command module shares: errors, output and the connection to the service."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from agent_orchestrator.api.client import ApiClient, ProtocolMismatch


class CliError(Exception):
    """User-facing failure; printed to stderr, exit code 1."""


def table(headers: list[str], rows: list[list[Any]]) -> str:
    cells = [[str(c) if c is not None else "-" for c in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in cells)) if cells else len(h) for i, h in enumerate(headers)]
    lines = ["  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip()]
    lines += ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in cells]
    return "\n".join(lines)


def indent(text: str, prefix: str = "    ") -> str:
    return "\n".join(prefix + ln for ln in text.splitlines())


def emit(args: argparse.Namespace, result: Any, text: str) -> None:
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else text)


def call_service(args: argparse.Namespace, body: Callable[[ApiClient], Awaitable[int]]) -> int:
    """Run `body` with a client connected to `args.socket`; its result is the exit code."""

    async def run() -> int:
        client = ApiClient(args.socket)
        try:
            await client.connect()
        except (FileNotFoundError, ConnectionRefusedError, PermissionError) as exc:
            raise CliError(f"служба недоступна (сокет {args.socket}): {exc.strerror or exc}") from exc
        except ProtocolMismatch as exc:
            raise CliError(str(exc)) from exc
        try:
            return await body(client)
        finally:
            await client.close()

    return asyncio.run(run())
