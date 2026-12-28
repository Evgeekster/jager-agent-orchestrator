"""What a reader could not see, or would see in another order, is spelled out."""
import sys

import pytest

from agent_orchestrator.textsafe import hidden_part, plain


def test_plain_shows_what_a_terminal_would_act_on_or_hide():
    assert plain("красный\tтаб\nстрока") == "красный\tтаб\nстрока"
    assert plain("\x1b[31mred\x1b[0m") == "<U+001B>[31mred<U+001B>[0m"
    assert plain("a\rb\x08c\x7fd\x9b31me\x00") == "a<U+000D>b<U+0008>c<U+007F>d<U+009B>31me<U+0000>"
    assert plain("a\u202eb\u2066c\u200bd\ufeff\u00ad\U000e0041") == (
        "a<U+202E>b<U+2066>c<U+200B>d<U+FEFF><U+00AD><U+E0041>")
    assert plain("a\u2028b\u2029c") == "a<U+2028>b<U+2029>c"


def test_plain_shows_blank_letters_and_stray_selectors():
    assert plain("a\u3164b\u115f\u1160\u2800\uffa0") == "a<U+3164>b<U+115F><U+1160><U+2800><U+FFA0>"
    assert plain("a\ufe0f \ufe00\U000e0101") == "a<U+FE0F> <U+FE00><U+E0101>"
    assert plain("a\u200db \U0001f600\u200dx \u2800\ufe0f") == "a<U+200D>b \U0001f600<U+200D>x <U+2800><U+FE0F>"
    assert plain("\u2764\ufe0f\ufe0f") == "\u2764\ufe0f<U+FE0F>"


@pytest.mark.parametrize("emoji", [
    "Готово ✅", "Внимание \u26a0\ufe0f!", "Люблю \u2764\ufe0f", "1\ufe0f\u20e3 шаг", "\U0001f468\u200d\U0001f4bb код",
    "\U0001f9d1\U0001f3fd\u200d\U0001f680", "\U0001f3f3\ufe0f\u200d\U0001f308", "\U0001f1f7\U0001f1fa", "\u2194\ufe0f", "\u203c\ufe0f",
])
def test_plain_leaves_ordinary_emoji_alone(emoji):
    assert plain(emoji) == emoji == plain(plain(emoji))


@pytest.mark.parametrize("code", [
    0x034F, 0x17B4, 0x180B, 0x180F, 0xFDD0, 0xFDD1, 0xFFFE, 0x1FFFF, 0x2065, 0xFFF0, 0xFFFC, 0xE0001, 0xE0041, 0xE0FFF,
    0x00A0, 0x1680, 0x2000, 0x2003, 0x200A, 0x202F, 0x205F, 0x3000, 0x1D159, 0x1D173, 0xD800,
])
def test_blank_characters_are_spelled_out(code):
    assert plain(f"a{chr(code)}b") == f"a<U+{code:04X}>b"


def test_letters_of_ordinary_scripts_stay():
    text = "Ёлка naïve ñ 中文 한국어 العربية עברית हिन्दी ไทย e\u0301 №1 €5 → ✓"
    assert plain(text) == text and hidden_part(text) == ""


def test_hidden_part_shows_the_text_only_when_something_was_hidden():
    assert hidden_part("Makefile\u200b") == "Makefile<U+200B>"


def test_the_result_never_changes_when_shown_again():
    everything = "".join(map(chr, range(sys.maxunicode + 1)))
    assert plain(plain(everything)) == plain(everything)


@pytest.mark.parametrize("text", ["a =\ufe0f= b", "x <\u200d> y", "a +\ufe0f b", "1 |\ufe0f| 2", "~\ufe0f", "$\ufe0f", "^\ufe0f"])
def test_operators_of_code_are_no_emoji(text):
    assert "<U+" in plain(text)


def test_settings_know_no_exceptions():
    """In a path or a command a character nobody sees is never harmless, not even beside an emoji."""
    assert hidden_part("docs/\u26a0\ufe0f.md") == "docs/\u26a0<U+FE0F>.md"
    assert hidden_part("1\ufe0f\u20e3") and hidden_part("\U0001f468\u200d\U0001f4bb")
    assert not hidden_part("docs/\U0001f680.md")
