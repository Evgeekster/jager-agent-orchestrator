"""Making untrusted text honest: what a reader could not see, or would see in another order, is spelled out.

Shared by the command line and the app. No dependencies on either.
"""

from __future__ import annotations

import re
import unicodedata

# Characters that render as nothing or as a blank, beyond what the Unicode categories below already say:
# default-ignorable code points (some of them unassigned), blank letters and symbols, and the object placeholder.
_BLANK = (
    (0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x2065, 0x2065), (0x2800, 0x2800),
    (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0xFFFC, 0xFFFC), (0x13441, 0x13442),
    (0x1D159, 0x1D159), (0xE0000, 0xE0FFF),
)


def _hidden(char: str) -> bool:
    """Controls, reordering marks, noncharacters, and whatever looks like nothing or like an ordinary space."""
    code = ord(char)
    if char in "\t\n ":
        return False
    return (
        unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp", "Zs")
        or 0xFDD0 <= code <= 0xFDEF or code & 0xFFFE == 0xFFFE
        or any(first <= code <= last for first, last in _BLANK)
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
    """A picture. The operators of code are symbols to Unicode as well, but nobody joins or colours them."""
    return not char.isascii() and (char in "\u203c\u2049\u3030" or (unicodedata.category(char) in ("So", "Sm") and not _hidden(char)))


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
    """Agent-made text that can neither drive a terminal or a text widget nor hide or reorder a part of itself."""
    out, start = [], 0
    for m in _EMOJI_GLUE.finditer(text):
        if _inside_emoji(text, m.start()):
            out += [text[start:m.start()].translate(_VISIBLE), m[0]]
            start = m.end()
    return "".join([*out, text[start:].translate(_VISIBLE)])


def hidden_part(text: str) -> str:
    """'' if `text` shows everything it holds, else the text with the hidden characters spelled out.

    For settings: no exceptions, a selector or a joiner inside an emoji is hidden there too.
    """
    shown = text.translate(_VISIBLE)
    return shown if shown != text else ""
