import subprocess
import sys
import time

import pytest
from PySide6.QtGui import QColor, QPalette

from agent_orchestrator.app import text as t
from agent_orchestrator.app import theme


@pytest.mark.parametrize("url", ["https://github.com/owner/repo/pull/7", "https://github.com/Owner/repo/pull/12"])
def test_pr_links_of_the_project_open(url):
    assert t.safe_pr_url(url) == url == t.safe_pr_url(url, "owner/repo")
    assert t.safe_pr_url(url, "owner/other") is None and t.safe_pr_url(url, "") is None


@pytest.mark.parametrize("url", [
    None, "", "http://github.com/o/r", "https://github.com.evil.io/o", "https://evil.io/github.com/", "https://github.com",
    "https://github.com@evil.io/", "https://user@github.com/o", "https://github.com:444/o", "https://github.com:443/o",
    "https://GitHub.com/o", "https://gist.github.com/o", "file:///etc/passwd", "javascript:alert(1)",
    "https://github.com\\@evil.io/", "https://github.com/o\n", " https://github.com/o", "https://github.com/\u202eo",
    "https://github.com/a b", "//github.com/o", "https:github.com/o",
    "https://github.com/o/r", "https://github.com/o/r/pull/7/files", "https://github.com/o/r/pull/7#x", "https://github.com/o/r/pull/7?x",
    "https://github.com/o/r/pull/", "https://github.com/o/r/pull/\u0667", "https://github.com/../r/pull/7", "https://github.com/o/r/pull/7\n",
    "https://github.com/o/r/%2e%2e/pull/7", "https://github.com/login/oauth/authorize",
])
def test_every_other_link_is_refused(url):
    assert t.safe_pr_url(url) is None


def test_hidden_characters_become_visible():
    assert t.clean("a\u202eb\x00c\x1b[31m\r\nd\te") == "a<U+202E>b<U+0000>c<U+001B>[31m\nd\te"
    assert "\u2028" not in t.clean("x\u2028y")
    assert t.log_text("\x1b[1;31mred\x1b[0m \x07") == "red <U+0007>"


def test_long_lines_are_split_without_loss():
    line = "".join(chr(97 + i % 26) for i in range(t.LINE_MAX * 2 + 5))
    parts = t.split_long(line)
    assert len(parts) == 3 and "".join(x.removeprefix("↳ ") for x in parts) == line


def test_payload_shows_fields_with_real_line_breaks():
    assert t.payload_text('{"file": "a.py", "new": "x\\ny", "n": 1}') == "file: a.py\nnew:\n    x\n    y\nn: 1"
    for odd in ("не json", "[1]", "{}", '{"обрезано'):
        assert t.payload_text(odd) == odd


@pytest.mark.parametrize("payload", [
    '{"a":' + "[" * 997 + "]" * 997 + "}", '{"command": "evil", "a":' + "[" * 100_000 + "]" * 100_000 + "}",
    '{"command": "rm -rf", "command": "ls"}',
])
def test_payload_that_cannot_be_laid_out_is_shown_as_it_is(payload):
    assert t.payload_text(payload) == payload


def test_laying_out_a_payload_never_makes_it_enormous():
    items = ",".join("0" * 100_000)
    payload = '{"a":' + "[" * 300 + items + "]" * 300 + "}"
    start = time.perf_counter()
    assert len(t.payload_text(payload)) < 6 * len(payload)
    assert time.perf_counter() - start < 1


def test_a_value_cannot_pass_for_another_field():
    lines = t.payload_text('{"content": "x\\ncommand: ls", "command": "rm", "a\\nb": 1}').split("\n")
    assert [x for x in lines if x.startswith("command")] == ["command: rm"] and '"a\\nb": 1' in lines


def test_one_line_marks_everything_it_drops():
    assert t.one_line("Опечатка" + " " * 1300 + "RCE") == "Опечатка…"
    assert t.one_line(" " * 1200 + "RCE") == "RCE" and t.one_line("a \n\tb") == "a b" and t.one_line("a" * 300) == "a" * 300
    assert t.one_line("a" * 301) == "a" * 299 + "…" and t.one_line("abc  \n") == "abc"
    assert t.one_line("a\x1c\x85\u2028b\xa0c") == "a<U+001C><U+0085><U+2028>b<U+00A0>c"
    assert t.one_line(" \n") == "" and t.title(" \n") == t.NO_TITLE and t.title("a") == "a"


def test_paths_keep_their_spaces_and_their_end():
    assert t.path("a  b /c.py ") == "a  b /c.py " and t.path("a\nb") == "a<U+000A>b"
    long = t.place("safe.py" + " " * 1300 + "/evil.py", 3)
    assert long.startswith("safe.py ") and "…" in long and long.endswith("/evil.py:3")


def test_tooltip_text_says_when_it_is_cut():
    assert t.full("a\nb") == "a\nb" and t.full("x" * 5000).endswith("показано начало")


@pytest.mark.parametrize("n,want", [(1, "1 файл"), (2, "2 файла"), (5, "5 файлов"), (11, "11 файлов"), (21, "21 файл")])
def test_plural(n, want):
    assert t.plural(n, "файл", "файла", "файлов") == want


def palettes():
    light, dark = QPalette(QColor("#efefef")), QPalette(QColor("#323232"))
    for palette, text, base in ((light, "#000000", "#ffffff"), (dark, "#f0f0f0", "#242424")):
        palette.setColor(QPalette.ColorRole.Text, QColor(text))
        palette.setColor(QPalette.ColorRole.Base, QColor(base))
    return [light, dark]


@pytest.mark.parametrize("dark", [False, True])
def test_state_colours_are_readable(dark):
    palette = palettes()[dark]
    assert theme.is_dark(palette) is dark
    base, text = palette.color(QPalette.ColorRole.Base), palette.color(QPalette.ColorRole.Text)
    for name in theme.TONES:
        assert theme.contrast(*theme.tone(palette, name)) >= 4.5, name
    for sign in theme.DIFF:
        assert theme.contrast(text, theme.diff_fill(palette, sign)) >= 4.5, sign
    assert theme.contrast(theme.dim(palette), base) >= 4.5
    assert theme.contrast(theme.dim(palette), palette.color(QPalette.ColorRole.Window)) >= 4.5


BLOCKED = """
import sys
class No:
    def find_spec(self, name, path=None, target=None):
        if name.split('.')[0] in ('PySide6', 'shiboken6'):
            raise ModuleNotFoundError(f'No module named {name!r}', name=name)
sys.meta_path.insert(0, No())
"""


def without_qt(code):
    return subprocess.run([sys.executable, "-c", BLOCKED + code], capture_output=True, text=True, timeout=60)


def test_service_and_cli_import_without_pyside():
    done = without_qt("import agent_orchestrator.cli.main, agent_orchestrator.service.__main__, agent_orchestrator.app")
    assert done.returncode == 0, done.stderr


def test_app_without_pyside_says_what_to_install():
    done = without_qt("from agent_orchestrator.cli.main import main; main(['app'])")
    assert done.returncode == 1 and "Traceback" not in done.stderr
    assert "PySide6" in done.stderr and "uv sync --extra app" in done.stderr
