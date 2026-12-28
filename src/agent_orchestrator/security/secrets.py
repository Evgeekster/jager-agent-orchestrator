"""Finds secrets in a DEV attempt's changes before they become a commit."""

from __future__ import annotations

import codecs
import fnmatch
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass

KEY_HEADER = r"-----BEGIN (?:[A-Z0-9]{1,20} ){0,4}PRIVATE KEY(?: BLOCK)?-----"
PRIVATE_KEY = "закрытый ключ"
OWN_TOKEN = "токен сервиса"
PATTERNS: dict[str, str] = {
    "токен GitHub": r"gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{40,255}",
    "ключ Anthropic": r"sk-ant-[A-Za-z0-9_-]{20,255}",
    "ключ AWS": r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])",
    "ключ Google": r"(?<![A-Za-z0-9])AIza[A-Za-z0-9_-]{35}",
    "токен Slack": r"xox[abeoprs]-[A-Za-z0-9-]{10,255}",
    "токен бота Telegram": r"(?<![0-9A-Za-z])[0-9]{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])",
    PRIVATE_KEY: KEY_HEADER,
}
_COMPILED = {kind: re.compile(pattern) for kind, pattern in PATTERNS.items()}
ANY_KEY = re.compile("|".join(p for kind, p in PATTERNS.items() if kind != PRIVATE_KEY))
_ANY = re.compile("|".join(PATTERNS.values()))
_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class SecretHit:
    file: str
    line: int  # 0: the file name itself
    kind: str  # never the value


def _path(header: str) -> str:
    path = header.removesuffix("\t")
    if path.startswith('"'):  # git's C-style quoting
        path = codecs.escape_decode(path[1:-1].encode())[0].decode(errors="replace")
    return path.removeprefix("b/")


def _added_lines(diff: str) -> Iterator[tuple[str, int, str]]:
    """(file, line number, text); line 0 carries a `diff --git` header. Counts lines instead of trusting
    prefixes: an added line may itself look like a header."""
    file, line, old_left, new_left = "", 0, 0, 0
    for text in diff.split("\n"):  # not splitlines(): a form feed does not end a line for git
        if old_left > 0 or new_left > 0:
            mark = text[:1]
            if mark == "+":
                yield file, line, text[1:]
                line, new_left = line + 1, new_left - 1
            elif mark == "-":
                old_left -= 1
            elif mark != "\\":
                line, old_left, new_left = line + 1, old_left - 1, new_left - 1
        elif m := _HUNK.match(text):
            old_left, line, new_left = int(m[1] or 1), int(m[2]), int(m[3] or 1)
        elif text.startswith("+++ "):
            file = _path(text[4:])
        elif text.startswith("diff --git "):
            yield text, 0, text


def scan_diff(diff: str, known: Sequence[str], exceptions: Iterable[str]) -> list[SecretHit]:
    """`known`: the service's own tokens, found in any usual encoding and never excepted. An exception is the
    exact text found or a glob for the file path; it applies to the known formats only."""
    from .redact import Redactor  # it builds on the patterns above

    own = Redactor(known)
    allowed = [e for e in exceptions if e]
    hits: list[SecretHit] = []
    for file, number, text in _added_lines(diff):
        plain = text.replace("\0", "")  # UTF-16
        name = file if number else own.redact(file.removeprefix("diff --git "))
        if own.known(plain) != plain:
            hits.append(SecretHit(own.redact(name), number, OWN_TOKEN))
        elif _ANY.search(plain) and not any(fnmatch.fnmatchcase(file, e) for e in allowed):
            for kind, pattern in _COMPILED.items():
                if any(m[0] not in allowed for m in pattern.finditer(plain)):
                    hits.append(SecretHit(own.redact(name), number, kind))
                    break
    return hits
