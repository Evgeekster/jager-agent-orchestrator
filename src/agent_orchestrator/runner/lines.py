"""Line reading that no output can break: asyncio's readline() raises on a line over its limit."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

CHUNK = 64 * 1024
CUT_MARK = " ...[строка обрезана]"


async def read_lines(stream: asyncio.StreamReader, max_line: int) -> AsyncIterator[str]:
    """Decoded lines without their ends; the rest of a line longer than `max_line` bytes is dropped, marked."""
    parts: list[bytes] = []
    size = 0
    cut = False

    def take() -> str:
        nonlocal size, cut
        text = b"".join(parts).decode("utf-8", errors="replace").rstrip("\r") + (CUT_MARK if cut else "")
        parts.clear()
        size, cut = 0, False
        return text

    while chunk := await stream.read(CHUNK):
        *ended, rest = chunk.split(b"\n")
        for i, piece in enumerate([*ended, rest]):
            room = max_line - size
            if len(piece) > room:
                piece, cut = piece[:room], True
            parts.append(piece)
            size += len(piece)
            if i < len(ended):
                yield take()
    if size or cut:
        yield take()
