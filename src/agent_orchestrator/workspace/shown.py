"""Whether a reviewer is really shown a change. Shares no code with what renders the diff (diffs.py): it takes the
finished text and git's own output, and has to find every line of the one in the other."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
_BINARY = re.compile(r"\[binary file, its content is NOT SHOWN: (\d+) bytes, git blob ([0-9a-f]{40,64})\. .*such a file is a finding\]$")
_OLD_BINARY = "[the old content was binary: removed lines are not shown]"


@dataclass
class _File:
    name: str
    head: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    kept: "hashlib._Hash" = field(default_factory=hashlib.sha256)  # hunk headers, added and context lines
    removed: "hashlib._Hash" = field(default_factory=hashlib.sha256)
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys("+- \\", 0))
    announced: list[int] = field(default_factory=lambda: [0, 0])  # lines of the old and the new side, by the hunk headers
    hunks: int = 0
    new_nul: bool = False
    old_nul: bool = False


def _name(header: str) -> str:
    """`diff --git a/X b/X` without renames: both halves are the same."""
    both = header[len("diff --git "):]
    half = both[:len(both) // 2]
    if half.startswith('"'):
        half = half[1:-1].encode().decode("unicode_escape").encode("latin-1", "backslashreplace").decode("utf-8", "backslashreplace")
    return half[2:]


class DiffLedger:
    """Reads `git diff --text`. Inside a hunk every line has a sign, so whatever a file contains, a line that starts
    with `diff --git ` or `@@ ` is git's own. A line longer than `longest` cannot have been shown: it is not kept,
    and then its file only passes as a binary one."""

    def __init__(self, longest: int) -> None:
        self.files: list[_File] = []
        self._longest, self._rest = longest, b""

    def feed(self, data: bytes) -> None:
        *lines, rest = (self._rest + data).split(b"\n")
        for line in lines:
            self.line(line.decode("utf-8", "backslashreplace"))
        self._rest = rest if len(rest) <= self._longest else rest[:1] + b"[too long]" + (b"\0" if b"\0" in rest else b"")

    def close(self) -> None:
        if self._rest:
            self.line(self._rest.decode("utf-8", "backslashreplace"))
            self._rest = b""

    def line(self, line: str) -> None:
        if line.startswith("diff --git "):
            self.files.append(_File(_name(line), [line]))
            return
        if not self.files:
            self.files.append(_File("?", [line]))  # git never starts like this
            return
        file, data = self.files[-1], line.encode() + b"\n"
        if line.startswith("@@ "):
            file.hunks += 1
            file.kept.update(data)
            if m := _HUNK.match(line):
                file.announced[0] += int(m[1] or 1)
                file.announced[1] += int(m[2] or 1)
        elif not file.hunks:
            (file.notes if line.startswith("[") else file.head).append(line)
        elif line[:1] == "-":
            file.counts["-"] += 1
            file.removed.update(data)
            file.old_nul |= "\0" in line
        else:
            file.kept.update(data)
            if line[:1] in file.counts:
                file.counts[line[:1]] += 1
            file.new_nul |= "\0" in line


def declared(text: str) -> list[str]:
    """The blobs that `text` says are not shown."""
    return [m[2] for line in text.split("\n") if (m := _BINARY.match(line))]


def not_shown(text: str, git: DiffLedger, numstat: bytes, sizes: dict[str, int]) -> str | None:
    """The first file whose change `text` does not show in full, and why; None if there is none. `numstat`: of
    `git diff --numstat -z`; `sizes`: of the declared blobs."""
    shown = DiffLedger(0)
    for line in text.removesuffix("\n").split("\n") if text else []:
        shown.line(line)
    names = [f.name for f in git.files]
    if names != [f.name for f in shown.files]:
        lost = next((n for n in names if n not in {f.name for f in shown.files}), "порядок или число файлов")
        return f"{lost}: файл не показан"
    added: dict[str, int] = {}
    for real, seen in zip(git.files, shown.files):
        added[real.name] = added.get(real.name, 0) + real.counts["+"]
        if real.announced != [real.counts[" "] + real.counts["-"], real.counts[" "] + real.counts["+"]]:
            return f"{real.name}: вывод git неполон"
        if (why := _difference(real, seen, sizes)) is not None:
            return f"{real.name}: {why}"
    listed = {}
    for row in filter(None, numstat.split(b"\0")):
        count, _, name = row.split(b"\t", 2)
        key = name.decode("utf-8", "backslashreplace")
        listed[key] = None if count == b"-" or listed.get(key, 0) is None else listed.get(key, 0) + int(count)
    if listed.keys() != added.keys():
        return f"{min(listed.keys() ^ added.keys())}: git называет другие файлы"
    for name, count in listed.items():
        # None: binary for git, for its content or by an attribute. A file that became a symlink is twice in the diff,
        # as deleted and as new, but --numstat compares the two; both parts have been looked at above.
        if count is not None and names.count(name) == 1 and count != added[name]:
            return f"{name}: git насчитал другое число добавленных строк"
    return None


def _difference(real: _File, seen: _File, sizes: dict[str, int]) -> str | None:
    if real.head != seen.head:
        return "заголовок не показан полностью"
    if seen.notes and (m := _BINARY.match(seen.notes[-1])):
        blob = next((h[6:].partition(" ")[0].partition("..")[2] for h in real.head if h.startswith("index ")), "")
        if len(seen.notes) != 1 or seen.hunks or not real.new_nul or m[2] != blob or sizes.get(blob) != int(m[1]):
            return "содержимое не показано, а данные о двоичном файле неверны"
        return None
    if seen.kept.digest() != real.kept.digest():
        return "добавленный текст не показан полностью"
    if seen.notes == [_OLD_BINARY]:
        return None if real.old_nul and not seen.counts["-"] else "удалённый текст не показан"
    if seen.notes:
        return "непонятная пометка"
    return None if seen.removed.digest() == real.removed.digest() else "удалённый текст не показан полностью"
