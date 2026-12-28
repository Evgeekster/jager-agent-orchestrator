"""Line reading that no output can break: asyncio's readline() raises on a line over its limit."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

CHUNK = 64 * 1024
CUT_MARK = " ...[строка обрезана]"  # for whoever shows a cut line


async def read_lines(stream: asyncio.StreamReader, max_line: int) -> AsyncIterator[tuple[str, bool]]:
    """(line without its end, was it cut); what a line has beyond `max_line` bytes is dropped, never buffered."""
    parts: list[bytes] = []
    size = 0
    cut = False

    def take() -> tuple[str, bool]:
        nonlocal size, cut
        line = b"".join(parts).decode("utf-8", errors="replace").rstrip("\r"), cut
        parts.clear()
        size, cut = 0, False
        return line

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
