"""Keeps tokens and keys out of everything the service writes, publishes or sends."""

from __future__ import annotations

import base64
import json
import logging
import re
from collections.abc import Callable, Iterable
from typing import Any, TypeVar
from urllib.parse import quote

from pydantic import BaseModel

from .secrets import ANY_KEY, KEY_HEADER

MASK = "***"
MIN_LENGTH = 8  # a shorter "token" would eat ordinary text
KEY_MAX = 20_000  # characters between BEGIN and END
_BEGIN = re.compile(KEY_HEADER)
_END = re.compile(KEY_HEADER.replace("BEGIN", "END"))
# What follows a header whose END is missing: base64 lines, real or JSON-escaped newlines, diff marks.
# Agents write this text: no two branches may match the same character, or a crafted line never ends.
_KEY_GAP = re.compile(r"(?:[\s+-]|\\[nrt])*")
_KEY_CHUNK = re.compile(r"[A-Za-z0-9+/=]{16,}")
_KEY_LINE = re.compile(r"[+-]?(?:[A-Za-z0-9+/=]*|(?:Proc-Type|DEK-Info|Version|Comment): .*)")  # stripped
_ESCAPE = re.compile(r"\\u00([0-7][0-9a-fA-F])|\\(/)")
M = TypeVar("M", bound=BaseModel)


def _derived(value: str) -> set[str]:
    raw = value.encode()
    forms = {value, json.dumps(value)[1:-1], quote(value, safe=""), quote(value), raw.hex(), raw.hex().upper()}
    for data in (raw, b"x-access-token:" + raw):  # the second is git's basic authorization
        for shift in range(3):  # what stands before the token in the encoded text shifts it
            encoded = base64.b64encode(b"\0" * shift + data).decode()
            first, last = -(-shift * 8 // 6), (shift + len(data)) * 8 // 6
            part = encoded[first:last]  # only characters the token alone decides
            forms |= {part, part.replace("+", "-").replace("/", "_")}
    return forms


class Redactor:
    """Replaces the given values, their usual encodings (percent, hex, base64) and keys of known formats by ***.

    This prevents accidental leaks only. An agent that can read the Claude token can always encode it in a way
    no filter knows. Redact before cutting: half a token is not recognisable.
    """

    def __init__(self, values: Iterable[str | None]) -> None:
        self.values = [v for v in values if v and len(v) >= MIN_LENGTH]
        forms = sorted({f for v in self.values for f in _derived(v)}, key=len, reverse=True)
        self._known = re.compile("|".join(map(re.escape, forms))) if forms else None

    def known(self, text: str) -> str:
        """Only the service's own tokens: for what the author typed."""
        return self._known.sub(MASK, text) if self._known else text

    def redact(self, text: str) -> str:
        return ANY_KEY.sub(MASK, self._private_keys(self.known(text)))

    @staticmethod
    def _private_keys(text: str) -> str:
        out: list[str] = []
        done = 0
        end = None
        exhausted = False
        for begin in _BEGIN.finditer(text):
            if begin.start() < done:
                continue
            if not exhausted and (end is None or end.start() < begin.end()):
                end = _END.search(text, begin.end())
                exhausted = end is None
            if (
                end is not None and end.start() >= begin.end() and end.start() - begin.end() <= KEY_MAX
                and '"' not in text[begin.end():end.start()]  # never across the end of a JSON string
            ):
                stop = end.end()
            else:
                stop = begin.end()
                while chunk := _KEY_CHUNK.match(text, _KEY_GAP.match(text, stop).end()):  # type: ignore[union-attr]
                    stop = chunk.end()
            out += [text[done:begin.start()], MASK]
            done = stop
        return "".join([*out, text[done:]]) if out else text

    def line_filter(self) -> Callable[[str], str]:
        """`redact` for text that arrives line by line: remembers that it is inside a private key."""
        inside = False

        def feed(line: str) -> str:
            nonlocal inside
            if inside:
                if _END.search(line):
                    inside = False
                    return MASK
                if _KEY_LINE.fullmatch(line.strip()):
                    return MASK
                inside = False
            begins = list(_BEGIN.finditer(line))
            inside = bool(begins) and not _END.search(line, begins[-1].end())
            return self.redact(line)

        return feed

    def deep(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, list):
            return [self.deep(v) for v in value]
        if isinstance(value, dict):
            return {self.deep(k): self.deep(v) for k, v in value.items()}
        return value

    def model(self, model: M) -> M:
        return type(model).model_validate(self.deep(model.model_dump()))

    def known_model(self, model: M) -> M:
        """`known` for every string of what the author saves."""
        own = _KnownOnly(self)
        return type(model).model_validate(own.deep(model.model_dump()))

    def redact_line(self, raw: str) -> str:
        """One stream-json line, or whatever came instead. JSON escapes are decoded first, or \\u0067hp_...
        would pass."""
        try:
            return json.dumps(self.deep(json.loads(raw)), ensure_ascii=False)
        except (ValueError, RecursionError):
            decoded = _ESCAPE.sub(lambda m: m[2] or chr(int(m[1], 16)), raw)
            clean = self.redact(decoded)
            return clean if clean != decoded else self.redact(raw)


class _KnownOnly(Redactor):
    def __init__(self, source: Redactor) -> None:
        self._known = source._known

    def redact(self, text: str) -> str:
        return self.known(text)


class RedactingFormatter(logging.Formatter):
    """Redacts the finished record: message, arguments and traceback alike."""

    def __init__(self, redactor: Redactor, fmt: str) -> None:
        super().__init__(fmt)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self._redactor.redact(super().format(record))
