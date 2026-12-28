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

from .secrets import ANY_KEY, KEY_HEADER, mask_url_passwords, mixed

MASK = "***"
MIN_LENGTH = 8  # a shorter "token" would eat ordinary text
_BEGIN = re.compile(KEY_HEADER)
_MARK = re.compile(KEY_HEADER.replace("BEGIN", "(BEGIN|END)"))
_BREAK = re.compile(r"(\\[nrt])")  # a line break as JSON and source code write it
_NUMBERED = re.compile(r"\s{0,20}\d{1,9}[\t:|→-]")  # as tools print the lines of a file
_AROUND = " \t\r\f\v\"'`,;+-\\"
_BARE = re.compile(r"[A-Za-z0-9+/=]+")
_RUN = re.compile(r"[A-Za-z0-9/][A-Za-z0-9+/=]{39,}")
_ARMOR = re.compile(r"(?:Proc-Type|DEK-Info|Version|Comment): ")
_HUNK = re.compile(r"@@ [^@\n]{1,100} @@ ?")
KEY_IDLE = 5  # lines without key material after which a key whose END is missing is masked by whole lines only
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
    # A match must not swallow the sign of a diff line that stands right before it.
    return {f.lstrip("+-") for f in forms}


class _KeyMask:
    """Masks private keys line by line, and only what looks like key material: everything else in and after a key
    stays, and so do line breaks and the signs of a diff. An agent chooses where BEGIN and END stand, so what is
    between them must never disappear as a whole. A key whose END is missing may go on after any amount of other text,
    in the next hunk of the same file for example: once other text has come, only whole lines are masked, and only
    those as long as keys are written, until END or the next file."""

    def __init__(self) -> None:
        self._inside, self._idle, self._after_material = False, 0, False
        self._strict = False  # other text, or the end of a hunk, came after BEGIN

    def line(self, text: str, end_follows: bool) -> str:
        if text.startswith("diff --git "):
            self._inside = False
        elif self._inside and text.startswith("@@ "):
            self._strict, self._after_material = True, False
            if m := _HUNK.match(text):  # git repeats a line of the file there
                return m[0] + self._rest(text[m.end():], False)
        return self._rest(text, end_follows)

    def _rest(self, text: str, end_follows: bool) -> str:
        marks = list(_MARK.finditer(text)) if "PRIVATE KEY" in text else []
        if not marks and not self._inside:
            return text
        out, done = [], 0
        for m in marks:
            before = text[done:m.start()]
            begins = m[1] == "BEGIN"
            out.append(self._material(before, not begins) if self._inside else before)
            out.append(MASK if begins or self._inside else m[0])
            self._inside, self._idle, self._after_material, self._strict = begins, KEY_IDLE, True, False
            done = m.end()
        rest = text[done:]
        out.append(self._material(rest, end_follows) if self._inside else rest)
        return "".join(out)

    def _material(self, text: str, end_follows: bool) -> str:
        pieces = _BREAK.split(text)  # the breaks themselves have odd indexes
        words = [i for i in range(0, len(pieces), 2) if pieces[i].strip(_AROUND)]
        for i in words:
            if self._inside:
                pieces[i] = self._piece(pieces[i], end_follows and i == words[-1])
        return "".join(pieces)

    def _piece(self, text: str, last: bool) -> str:
        start = m.end() if (m := _NUMBERED.match(text)) else 0
        core = text[start:].strip(_AROUND)
        parts = core.split()
        if parts and all(map(_BARE.fullmatch, parts)) and self._is_key(parts, last):
            masked = text[:start] + text[start:].replace(core, MASK, 1)
        elif self._strict:
            masked = text
        else:
            masked = _RUN.sub(lambda m: MASK if mixed(m[0]) else m[0], text)
        self._after_material = masked != text
        if self._after_material:
            self._idle = KEY_IDLE
        elif not _ARMOR.match(core):
            self._idle -= 1
            self._strict |= self._idle <= 0
        return masked

    def _is_key(self, parts: list[str], last: bool) -> bool:
        if any(len(p) >= 40 and mixed(p) if self._strict else len(p) >= 40 or len(p) >= 16 and mixed(p) for p in parts):
            return True
        tail = parts[0]  # what is left for the last line
        return self._after_material and len(parts) == 1 and len(tail) % 4 == 0 and (
            last and not self._strict or "=" in tail or mixed(tail))


class Redactor:
    """Replaces the given values, their usual encodings (percent, hex, base64) and keys of known formats by ***.

    This prevents accidental leaks only. An agent that can read the Claude token can always encode it in a way
    no filter knows. Redact before cutting: half a token is not recognisable. The number of lines and the first
    character of each never change, so a redacted diff is still the same diff.
    """

    def __init__(self, values: Iterable[str | None]) -> None:
        self.values = [v for v in values if v and len(v) >= MIN_LENGTH]
        forms = sorted({f for v in self.values for f in _derived(v)}, key=len, reverse=True)
        self._known = re.compile("|".join(map(re.escape, forms))) if forms else None

    def known(self, text: str) -> str:
        """Only the service's own tokens: for what the author typed."""
        return self._known.sub(MASK, text) if self._known else text

    def redact(self, text: str) -> str:
        return mask_url_passwords(ANY_KEY.sub(MASK, self._private_keys(self.known(text))))

    @staticmethod
    def _private_keys(text: str) -> str:
        first = _BEGIN.search(text)
        if first is None:
            return text
        start = text.rfind("\n", 0, first.start()) + 1
        lines = text[start:].split("\n")
        ends = ["PRIVATE KEY" in ln and (m := _MARK.search(ln)) is not None and m[1] == "END" for ln in lines]
        mask = _KeyMask()
        return text[:start] + "\n".join(mask.line(ln, after) for ln, after in zip(lines, [*ends[1:], False]))

    def line_filter(self) -> Callable[[str], str]:
        """`redact` for text that arrives line by line: remembers that it is inside a private key."""
        mask = _KeyMask()
        return lambda line: self.redact(mask.line(line, True))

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
