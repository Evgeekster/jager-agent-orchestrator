"""Reads `git diff --text` output as it arrives: a change may be larger than the memory to hold it."""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass, field

PIECE = 64 * 1024
_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def diff_path(header: str) -> str:
    """The path in what follows `+++ ` or `--- `."""
    path = header.removesuffix("\t")
    if path.startswith('"'):  # git's C-style quoting
        path = codecs.escape_decode(path[1:-1].encode())[0].decode(errors="backslashreplace")
    return re.sub(r"\A[ab]/", "", path)


class DiffReader:
    """Calls `header` for every line outside a hunk and `content` for the lines inside, with `file` and `number`
    (of the new version) set. A very long line comes in several pieces. Lines are counted instead of trusting
    prefixes: an added line may itself look like a header."""

    def __init__(self) -> None:
        self.file, self.number = "", 0
        self._next = self._old = self._new = 0
        self._rest, self._start, self._mark = b"", True, ""

    def header(self, line: str) -> None: ...

    def content(self, mark: str, piece: bytes, start: bool, end: bool) -> None: ...

    def feed(self, data: bytes) -> None:
        *lines, rest = (self._rest + data).split(b"\n")  # not splitlines(): a form feed does not end a line for git
        for line in lines:
            self._piece(line, True)
        if len(rest) >= PIECE:
            self._piece(rest, False)
            rest = b""
        self._rest = rest

    def close(self) -> None:
        if self._rest or not self._start:
            self._piece(self._rest, True)
        self._rest = b""

    def _piece(self, piece: bytes, end: bool) -> None:
        start, self._start = self._start, end
        if start:
            self._mark = self._begin(piece)
            if self._mark:
                piece = piece[1:]
        if self._mark:
            self.content(self._mark, piece, start, end)
        elif start:
            line = piece.decode("utf-8", "backslashreplace")
            if line.startswith(("+++ ", "--- ")) and line[4:] != "/dev/null":
                self.file = diff_path(line[4:])
            self.header(line)

    def _begin(self, line: bytes) -> str:
        """Kind of a line that starts here: its mark, or "" for a header."""
        if self._old <= 0 and self._new <= 0 and not line.startswith(b"\\"):
            if m := _HUNK.match(line[:200].decode("utf-8", "backslashreplace")):
                self._old, self._next, self._new = int(m[1] or 1), int(m[2]), int(m[3] or 1)
            return ""
        mark = line[:1].decode("latin-1")
        self.number = self._next
        if mark == "+":
            self._next, self._new = self._next + 1, self._new - 1
        elif mark == "-":
            self._old -= 1
        elif mark != "\\":
            mark = " "
            self._next, self._old, self._new = self._next + 1, self._old - 1, self._new - 1
        return mark


@dataclass
class Binary:
    """Stands for the content of a file that is not shown."""

    blob: str  # all zeros: deleted


@dataclass
class RenderedDiff:
    text: str
    size: int  # in bytes, of all of it, even if `text` was cut
    complete: bool = True  # False: `text` was cut
    sizes: dict[str, int] = field(default_factory=dict)  # of the whole diff, by file


class DiffRenderer(DiffReader):
    """The diff as a reader wants it: a file whose new content has a NUL byte is one line instead of its bytes.
    What .gitattributes says about a file does not matter.

    `limit` bounds the memory: about that much is kept of added and context lines and, apart from it, of removed ones,
    so that a removal never costs the reader a line of the new version. `size` counts everything that belongs into the
    text; `complete` says whether the text has it all."""

    def __init__(self, limit: int | None) -> None:
        super().__init__()
        self.parts: list[str | Binary] = []
        self.size = 0
        self.complete = True
        self.sizes: dict[str, int] = {}
        self.lines: dict[str, list[int]] = {}  # file -> added, deleted
        self.hidden: dict[str, str] = {}  # file -> "all" or "removed": lines not shown because they are binary
        self._room = limit
        self._reset()

    def _reset(self) -> None:
        self._head: list[str] = []
        self._body: list[tuple[bool, bytes]] = []  # (removed?, text)
        self._size = {False: 0, True: 0}  # by the same key: of all there was
        self._kept = {False: 0, True: 0}  # and of what is in `_body`
        self._blob = ""
        self._binary = self._old_binary = False

    def _add(self, removed: bool, data: bytes) -> None:
        self._size[removed] += len(data)
        if self._room is not None:
            data = data[:max(0, self._room - self._kept[removed])]
        if data:
            self._body.append((removed, data))
            self._kept[removed] += len(data)

    def header(self, line: str) -> None:
        if line.startswith("diff --git "):
            self._finish()
            self.file = line.rpartition(" b/")[2]
        elif line.startswith("index "):
            self._blob = line[6:].partition(" ")[0].partition("..")[2]
        if line.startswith("@@ "):
            self._add(False, line.encode() + b"\n")
        elif line:
            self._head.append(line + "\n")

    def content(self, mark: str, piece: bytes, start: bool, end: bool) -> None:
        removed = mark == "-"
        if start and mark in "+-":
            self.lines.setdefault(self.file, [0, 0])["+-".index(mark)] += 1
        if b"\0" in piece and not removed:
            self._binary, self._body = True, []
        elif b"\0" in piece:  # the new content stays visible
            self._old_binary = True
            self._body = [x for x in self._body if not x[0]]
        if not self._binary and not (removed and self._old_binary):
            self._add(removed, (mark.encode() if start else b"") + piece + (b"\n" if end else b""))

    def _finish(self) -> None:
        if not self._head:
            return
        parts: list[str | Binary] = ["".join(self._head)]
        body = [False] if self._old_binary else [False, True]
        if self._binary:
            self.hidden[self.file] = "all"
            parts.append(Binary(self._blob))
            size = 200  # the line that stands for it
        else:
            if self._old_binary:
                self.hidden[self.file] = "removed"
                parts.append("[the old content was binary: removed lines are not shown]\n")
            parts.append(b"".join(data for _, data in self._body).decode("utf-8", "backslashreplace"))
            size = sum(self._size[k] for k in body)
        size += sum(len(p.encode()) for p in parts[:-1] if isinstance(p, str))
        if not self._binary and any(self._kept[k] < self._size[k] for k in body):
            self.complete = False
        if self._room is None or self._room > 0:
            self.parts += parts
        else:
            self.complete = False
        if self._room is not None:
            self._room = max(0, self._room - size)
        self.size += size
        self.sizes[self.file] = self.sizes.get(self.file, 0) + size
        self._reset()

    def close(self) -> None:
        super().close()
        self._finish()


_GENERATED = {"node_modules", "vendor", ".venv", "venv", "site-packages", "__pycache__", "dist", "build", "target",
              "coverage", ".next", ".gradle", ".cache", "bower_components"}
_MOST = 0.9


def contributors(sizes: dict[str, int], count: int = 3) -> list[tuple[str, int, int]]:
    """(path, bytes, files) of what a change mostly consists of. A directory stands for all in it (its path ends in
    `/`): three small files say nothing about the thousands beside them. A directory that holds little but one other
    is left out in favour of that one, unless its name says already that nobody wrote the content by hand."""
    groups: dict[str, dict[str, int]] = {}
    for path, size in sizes.items():
        parts = path.split("/")
        depth = next((i for i, p in enumerate(parts[:-1]) if p in _GENERATED), 0)
        groups.setdefault("/".join(parts[:depth + 1]) + ("/" if len(parts) > depth + 1 else ""), {})[path] = size
    found = []
    for name, files in sorted(groups.items(), key=lambda g: -sum(g[1].values()))[:count]:
        total = sum(files.values())
        while name.endswith("/") and name.rsplit("/", 2)[-2] not in _GENERATED:
            inner: dict[str, dict[str, int]] = {}
            for path, size in files.items():
                head, slash, _ = path[len(name):].partition("/")
                inner.setdefault(name + head + slash, {})[path] = size
            best = max(inner, key=lambda k: sum(inner[k].values()))
            if sum(inner[best].values()) < _MOST * total:
                break
            name, files = best, inner[best]
        found.append((name, sum(files.values()), len(files)))
    return found
