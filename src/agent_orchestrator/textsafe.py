"""The one rule for showing text that agents wrote, in a terminal or in a window."""

from __future__ import annotations

import re
import unicodedata


def _hidden(char: str) -> bool:
    """Controls, reordering marks, and characters that look like nothing or like a space."""
    code = ord(char)
    return char not in "\t\n" and (
        unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp") or char in "\u115f\u1160\u2800\u3164\uffa0"
        or char in "\u180b\u180c\u180d\u180f" or 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF
    )


class _Visible(dict):
    """str.translate table: hidden characters become `<U+XXXX>`, the rest stays."""

    def __missing__(self, code: int) -> str:
        char = chr(code)
        self[code] = f"<U+{code:04X}>" if _hidden(char) else char
        return self[code]


_VISIBLE = _Visible()
_EMOJI_GLUE = re.compile("[\ufe0f\u200d]")


def _is_symbol(char: str) -> bool:
    return char in "\u203c\u2049\u3030" or (unicodedata.category(char) in ("So", "Sm") and not _hidden(char))


def _inside_emoji(text: str, i: int) -> bool:
    """Is the colour selector or the joiner at `i` a part of an emoji, as in a warning sign or a person at a laptop?"""
    before, after = text[i - 1:i] if i else "", text[i + 1:i + 2]
    if not before:
        return False
    if text[i] == "\ufe0f":
        return _is_symbol(before) or (before in "0123456789#*" and after == "\u20e3")
    skin_tone = "\U0001f3fb" <= before <= "\U0001f3ff"
    joinable = _is_symbol(before) or skin_tone or (before == "\ufe0f" and _inside_emoji(text, i - 1))
    return joinable and bool(after) and _is_symbol(after)


def plain(text: str) -> str:
    """Agent-made text that can neither drive the terminal nor hide or reorder a part of itself."""
    out, start = [], 0
    for m in _EMOJI_GLUE.finditer(text):
        if _inside_emoji(text, m.start()):
            out += [text[start:m.start()].translate(_VISIBLE), m[0]]
            start = m.end()
    return "".join([*out, text[start:].translate(_VISIBLE)])
