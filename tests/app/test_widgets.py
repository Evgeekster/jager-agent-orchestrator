"""Shared widgets: what the reader sees is what the text holds."""
import random
import sys
import time

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QTextCursor, QTextDocument, QWheelEvent
from PySide6.QtWidgets import QApplication, QLabel

from agent_orchestrator.app import text as t
from agent_orchestrator.app import theme, widgets
from agent_orchestrator.app.widgets import Combo, LiveLog, Part, Row, RowList, Sections, Spin, TextView, tip


def fill(view):
    end = time.monotonic() + 30
    while view.busy():
        assert time.monotonic() < end
        QApplication.processEvents()
    return view


def lines(view):
    block, out = view.document().begin(), []
    while block.isValid():
        out.append(block.text())
        block = block.next()
    return out


def diff(*rows, width=700, height=400):
    view = TextView("d", diff=True)
    view.resize(width, height)
    view.show()
    view.set_text("\n".join(rows))
    return fill(view)


def fills(view):
    """The background at the right edge of every visible row, as the sign it stands for."""
    QApplication.processEvents()
    image = view.viewport().grab().toImage()
    known = {theme.diff_fill(view.palette(), sign).name(): sign for sign in "+-@="}
    out, block = [], view.document().begin()
    while block.isValid():
        y = int(view.blockBoundingGeometry(block).translated(view.contentOffset()).center().y())
        colours = {image.pixelColor(x, y).name() for x in range(image.width() - 30, image.width())}  # between the letters
        out.append(next((sign for name, sign in known.items() if name in colours), ""))
        block = block.next()
    return out


# ---- text ----

def test_no_character_but_a_newline_starts_a_line(qapp):
    """Qt breaks lines at more characters than it documents, U+FDD0 among them."""
    document = QTextDocument()
    cursor = QTextCursor(document)
    for start in range(0, sys.maxunicode + 1, 0x1000):
        chars = [chr(c) for c in range(start, start + 0x1000) if c != 0x0A]
        cursor.insertText("".join(t.clean(c) for c in chars))
        assert document.blockCount() == 1, hex(start)
        document.clear()
    cursor.insertText(t.clean("a\nb"))
    assert document.blockCount() == 2


@pytest.mark.parametrize("kw", [{"diff": True}, {"log": True}, {"wrap": True}, {"mono": False}])
def test_text_is_never_laid_out_from_right_to_left(qapp, kw):
    view = TextView("x", **kw)
    view.set_text("\u05d0\u05d1\u05d2 = evil()\n" * 2)
    fill(view)
    assert view.document().begin().textDirection() == Qt.LayoutDirection.LeftToRight
    assert view.document().defaultTextOption().textDirection() == Qt.LayoutDirection.LeftToRight


@pytest.mark.parametrize("text", ["+" + "\x01" * 2_000_000, "+" + "\u200b" * 600_000])
def test_a_line_of_hidden_characters_does_not_freeze(qapp, text):
    view = TextView("d", diff=True)
    view.resize(600, 300)
    view.show()
    worst = start = time.perf_counter()
    view.set_text(text)
    worst = time.perf_counter() - start
    while view.busy():
        start = time.perf_counter()
        QApplication.processEvents()
        worst = max(worst, time.perf_counter() - start)
    assert worst < 0.6, worst


def test_tooltips_keep_spaces(qapp):
    assert "pre-wrap" in tip("a  b")


# ---- diffs ----

HEAD = ["diff --git a/x.sql b/x.sql", "index 1..2 100644", "--- a/x.sql", "+++ b/x.sql", "@@ -1,3 +1,3 @@ def f():"]


def test_diff_colours_follow_the_hunk_not_the_look_of_a_line(qapp):
    view = diff(*HEAD, "+++x; evil()", "--- drop table", " ctx", "+@@ no", "\\ No newline at end of file", *HEAD, "-old")
    assert fills(view) == [
        "=", "=", "=", "=", "@", "+", "-", "", "+", "", "=", "=", "=", "=", "@", "-"]


def test_the_rest_of_a_long_line_keeps_its_sign_and_colour(qapp):
    view = diff(*HEAD, "+" + "x" * 1995 + "evil()" + "y" * 2500, " " + "c" * 2100)
    assert [x[:3] for x in lines(view)[5:]] == ["+xx", "+↳ ", "+↳ ", " cc", " ↳ "]
    assert fills(view)[5:] == ["+", "+", "+", "", ""]


def test_a_joined_secret_does_not_hide_the_next_file(qapp):
    """Hiding a private key makes one line of many, so the numbers in @@ no longer add up."""
    view = diff("diff --git a/k b/k", "@@ -0,0 +1,30 @@", "+***", "diff --git a/z b/z", "--- a/z", "+++ b/z", "@@ -1 +1 @@", "-a")
    assert [(x.path, x.row) for x in view.sections] == [("k", 0), ("z", 3)] and fills(view)[3:] == ["=", "=", "=", "@", "-"]


def test_lines_with_right_to_left_letters_are_marked(qapp):
    view = diff(*HEAD, "+if (role != \"user\u05d0\" /* 1 */ ) x", "+plain")
    image = view.viewport().grab().toImage()
    mark = theme.tone(view.palette(), "warn")[0].name()
    marked = []
    for i in (5, 6):
        block = view.document().findBlockByNumber(i)
        y = int(view.blockBoundingGeometry(block).translated(view.contentOffset()).center().y())
        marked.append(image.pixelColor(2, y).name() == mark)
    assert marked == [True, False] and view.rtl_lines == 1


@pytest.mark.parametrize("header,name", [
    ("diff --git a/x b/x", "x"), ("diff --git a/a b/a b/a b/a", "a b/a"), ("diff --git a/old b/new", None),
    ('diff --git "a/\\321\\204 \\"q\\".txt" "b/\\321\\204 \\"q\\".txt"', 'ф "q".txt'), ("diff --git a/ b/", ""),
    ('diff --git "a/tab\\t1" "b/tab\\t1"', "tab\t1"), ('diff --git "a/x\\377.py" "b/x\\377.py"', "x\\xff.py"), ("diff --git x", None),
])
def test_names_in_diff_headers(header, name):
    reader = t.DiffReader()
    reader.read(header)
    assert reader.file == name


# ---- the log ----

def test_a_log_keeps_its_end_and_says_what_it_left_out(qapp, monkeypatch):
    monkeypatch.setattr(widgets, "LOG_BLOCKS", 1000)
    log = LiveLog()
    log.resize(400, 300)
    log.show()
    log.view.add_lines([f"строка {i}" for i in range(900)])
    fill(log.view)
    assert not log.earlier.text()
    log.view.add_lines([f"строка {i}" for i in range(900, 5000)])
    fill(log.view)
    assert lines(log.view)[0] == "строка 4000" and lines(log.view)[-1] == "строка 4999" and log.view.at_end()
    assert "4000" in log.earlier.text()
    bar = log.view.verticalScrollBar()
    bar.setValue(500)
    seen = log.view.firstVisibleBlock().text()
    log.view.add_lines(["ещё"] * 100)
    fill(log.view)
    assert log.view.firstVisibleBlock().text() == seen and "4100" in log.earlier.text()
    log.view.reset()
    assert not log.earlier.text()


# ---- lists ----

@pytest.mark.parametrize("change", ["other", "mixed"])
def test_a_long_list_changes_at_once(qapp, change):
    box = RowList("x")
    box.resize(300, 300)
    box.show()
    old, new = ([Row(f"{name}{i}", f"{name}{i}") for i in range(8000)] for name in "ab")
    rows = new if change == "other" else random.Random(1).sample(old + new, 12000)
    box.set_rows(old)
    start = time.perf_counter()
    box.set_rows(rows)
    assert time.perf_counter() - start < 0.5 and box.rows() == rows


def test_a_long_list_keeps_its_choice_and_place(qapp):
    rows = [Row(i, str(i)) for i in range(2000)]
    box, picked = RowList("x"), []
    box.resize(300, 300)
    box.show()
    box.set_rows(rows)
    box.pick(1000)
    box.picked.connect(picked.append)
    place = box.verticalScrollBar().value()
    box.set_rows(rows[1:] + rows[:1])
    assert box.current().key == 1000 and box.verticalScrollBar().value() == place and picked == []


# ---- sections ----

def test_titles_of_sections_are_not_in_any_text(qapp):
    box = Sections("Пусто")
    box.resize(400, 500)
    box.show()
    assert box.message() == "Пусто"
    box.set_parts([Part("Итог", "готово\n\nСТРОКА КОДА\nx = 1"), Part("Строка кода", "x = 2", mono=True), Part("Ещё 3")])
    QApplication.processEvents()
    texts = [v for v in box.findChildren(TextView) if v.isVisible()]
    titles = [x.text() for x in box.view.findChildren(QLabel) if x.isVisible()]
    assert titles == ["Итог", "Строка кода", "Ещё 3"] and len(texts) == 2
    assert not any("Итог" in v.toPlainText() for v in texts)
    QApplication.processEvents()
    assert texts[0].height() > texts[1].height() and texts[0].verticalScrollBar().maximum() == 0
    box.set_parts([Part(str(i), "x\n" * 1000) for i in range(200)])
    assert box.parts()[-1].title == "Ещё 120 не показаны"
    box.set_parts([])
    assert box.message() == "Пусто"


# ---- the wheel ----

def wheel(widget):
    at = QPointF(widget.rect().center())
    event = QWheelEvent(at, QPointF(widget.mapToGlobal(widget.rect().center())), QPoint(0, -120), QPoint(0, -120),
                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, event)


@pytest.mark.parametrize("editable", [False, True])
def test_the_wheel_changes_only_a_focused_box(ui, editable):
    combo, spin = Combo(), Spin()
    combo.addItems(["a", "b", "c"])
    combo.setEditable(editable)
    spin.setValue(5)
    for box in (combo, spin):
        ui.window.right.addWidget(box)
        ui.window.right.setCurrentWidget(box)
        box.show()
        ui.window.card.setFocus()
        wheel(box)
        assert not box.hasFocus()
    assert combo.currentText() == "a" and spin.value() == 5
    ui.window.activateWindow()
    spin.setFocus()
    ui.wait(spin.hasFocus)
    wheel(spin)
    assert spin.value() == 4


def test_a_context_line_does_not_look_like_the_header_of_a_file(qapp):
    view = diff(*HEAD, *(" " + x for x in HEAD), "+a")
    assert fills(view)[:5] == ["=", "=", "=", "=", "@"] and fills(view)[5:10] == [""] * 5


def test_rows_of_the_service_have_a_colour_of_their_own_in_a_log(qapp, monkeypatch):
    from agent_orchestrator.app.widgets import ServiceRow

    monkeypatch.setattr(widgets, "LOG_BLOCKS", 4)
    log = LiveLog()
    log.resize(400, 300)
    log.show()
    log.view.add_lines(["x"] * 4)
    log.view.add_lines(["12:00:00 • готово", ServiceRow("12:00:00 • готово"), "после"])  # the first rows are dropped
    fill(log.view)
    image = log.view.viewport().grab().toImage()
    fill_colour, seen, block = theme.tone(log.view.palette(), "info")[1].name(), [], log.view.document().begin()
    while block.isValid():
        y = int(log.view.blockBoundingGeometry(block).translated(log.view.contentOffset()).center().y())
        seen.append(image.pixelColor(image.width() - 5, y).name() == fill_colour)
        block = block.next()
    assert seen == [False, False, True, False]
