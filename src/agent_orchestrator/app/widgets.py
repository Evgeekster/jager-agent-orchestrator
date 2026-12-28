"""Shared widgets. Everything that shows text here treats it as plain text; use these instead of raw QLabel."""

from __future__ import annotations

import html
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QPersistentModelIndex, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QKeyEvent, QPainter, QPalette, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QLabel, QListView, QPlainTextEdit, QPushButton, QSizePolicy, QStackedWidget,
    QStyle, QStyledItemDelegate, QStyleOptionViewItem, QToolButton, QVBoxLayout, QWidget,
)

from . import theme
from .text import clean, log_text, split_long

GAP = 8
Index = QModelIndex | QPersistentModelIndex


# ---- labels ----

def set_tip(widget: QWidget, text: str) -> None:
    """Tooltips guess the format, so the text is escaped and declared rich."""
    widget.setToolTip(tip(text))


def tip(text: str) -> str:
    return f"<qt>{html.escape(clean(text)).replace(chr(10), '<br>')}</qt>" if text else ""


def caption(text: str) -> str:
    """Text for buttons and tabs, where a single & marks a shortcut."""
    return text.replace("&", "&&")


def label(text: str = "", *, bold: bool = False, larger: int = 0, wrap: bool = False, selectable: bool = False,
          quiet: bool = False) -> QLabel:
    w = QuietLabel() if quiet else PlainLabel()
    w.setTextFormat(Qt.TextFormat.PlainText)
    w.setText(text)
    w.setWordWrap(wrap)
    if bold or larger:
        font = w.font()
        font.setBold(bold)
        font.setPointSizeF(font.pointSizeF() + larger)
        w.setFont(font)
    if selectable:
        w.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard)
    if wrap:
        policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        policy.setHeightForWidth(True)
        w.setSizePolicy(policy)
    return w


class PlainLabel(QLabel):
    """QLabel guesses the height of wrapped text from a width of its own; this one uses the real width."""

    def _height(self) -> int:
        return max(self.heightForWidth(self.width() if self.width() > 60 else 500), 0)

    def sizeHint(self) -> QSize:
        return QSize(300, self._height()) if self.wordWrap() else super().sizeHint()

    def minimumSizeHint(self) -> QSize:
        return QSize(40, self._height()) if self.wordWrap() else super().minimumSizeHint()

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        if self.wordWrap() and event.size().width() != event.oldSize().width():
            self.updateGeometry()


class QuietLabel(PlainLabel):
    """Secondary text; follows the theme."""

    def __init__(self) -> None:
        super().__init__()
        self._recolour()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.ApplicationPaletteChange:
            self._recolour()

    def _recolour(self) -> None:
        from PySide6.QtGui import QGuiApplication

        palette = QGuiApplication.palette()
        palette.setColor(QPalette.ColorRole.WindowText, theme.dim(palette))
        self.setPalette(palette)


class Elided(QWidget):
    """One line that shortens itself; the full text is in the tooltip."""

    def __init__(self, text: str = "", *, bold: bool = False, larger: int = 0) -> None:
        super().__init__()
        font = self.font()
        font.setBold(bold)
        font.setPointSizeF(font.pointSizeF() + larger)
        self.setFont(font)
        self._text = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setText(text)

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        self._text = text
        self.setAccessibleName(text)
        set_tip(self, text)
        self.update()

    def sizeHint(self) -> QSize:
        m = self.fontMetrics()
        return QSize(m.horizontalAdvance(self._text), m.height() + 2)

    def minimumSizeHint(self) -> QSize:
        return QSize(40, self.sizeHint().height())

    def paintEvent(self, event: Any) -> None:
        painter = QPainter(self)
        text = self.fontMetrics().elidedText(self._text, Qt.TextElideMode.ElideRight, self.width())
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
                         | Qt.TextFlag.TextSingleLine | Qt.TextFlag.TextDontClip, text)


def chip_font(base: QFont) -> QFont:
    font = QFont(base)
    font.setPointSizeF(max(base.pointSizeF() - 1, 7))
    font.setWeight(QFont.Weight.DemiBold)
    return font


def chip_size(font: QFont, text: str) -> QSize:
    m = QFontMetrics(chip_font(font))
    return QSize(m.horizontalAdvance(text) + 14, m.height() + 4)


def paint_chip(painter: QPainter, rect: QRect, font: QFont, palette: QPalette, text: str, tone: str) -> None:
    ink, fill = theme.tone(palette, tone)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(fill)
    painter.drawRoundedRect(rect, 4, 4)
    painter.setPen(ink)
    painter.setFont(chip_font(font))
    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine, text)
    painter.restore()


class Chip(QWidget):
    def __init__(self, text: str = "", tone: str = "neutral") -> None:
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.set(text, tone)

    def set(self, text: str, tone: str = "neutral") -> None:
        self.text, self.tone = text, tone
        self.setAccessibleName(text)
        self.setVisible(bool(text))
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        return chip_size(self.font(), self.text)

    def paintEvent(self, event: Any) -> None:
        paint_chip(QPainter(self), self.rect(), self.font(), self.palette(), self.text, self.tone)


class Rule(QFrame):
    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(1)

    def paintEvent(self, event: Any) -> None:
        QPainter(self).fillRect(self.rect(), theme.line(self.palette()))


# ---- messages ----

class Notice(QWidget):
    """A coloured strip with text and optional buttons: warnings, block reasons, connection state."""

    def __init__(self, tone: str = "warn", glyph: str = "!") -> None:
        super().__init__()
        self._tone = tone
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(12, 6, 6, 6)
        self._row.setSpacing(GAP)
        self._glyph = label(glyph, bold=True)
        self._text = label(wrap=True, selectable=True)
        self._row.addWidget(self._glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        self._row.addWidget(self._text, 1)
        self._ink()
        self.hide()

    def add_button(self, text: str, clicked: Callable[[], Any]) -> QPushButton:
        button = QPushButton(caption(text))
        button.clicked.connect(lambda: clicked())
        self._row.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
        return button

    def text(self) -> str:
        return self._text.text()

    def show_text(self, text: str, tone: str | None = None, glyph: str | None = None) -> None:
        """Empty text hides the strip."""
        if tone is not None:
            self._tone = tone
        if glyph is not None:
            self._glyph.setText(glyph)
        self._text.setText(clean(text))
        self._ink()
        self.setVisible(bool(text))
        self.update()

    def _ink(self) -> None:
        from PySide6.QtGui import QGuiApplication

        ink, _ = theme.tone(QGuiApplication.palette(), self._tone)
        for w in (self._glyph, self._text):
            palette = QGuiApplication.palette()
            palette.setColor(QPalette.ColorRole.WindowText, ink)
            palette.setColor(QPalette.ColorRole.Text, ink)
            w.setPalette(palette)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.ApplicationPaletteChange:
            self._ink()

    def paintEvent(self, event: Any) -> None:
        ink, fill = theme.tone(self.palette(), self._tone)
        painter = QPainter(self)
        painter.fillRect(self.rect(), fill)
        painter.fillRect(QRect(0, 0, 4, self.height()), ink)


class Stateful(QStackedWidget):
    """A view, or in its place a message saying why there is nothing to see."""

    def __init__(self, view: QWidget) -> None:
        super().__init__()
        self.view = view
        page = QWidget()
        column = QVBoxLayout(page)
        column.setContentsMargins(24, 24, 24, 24)
        column.setSpacing(GAP)
        self._title = label(bold=True, wrap=True)
        self._detail = label(wrap=True, quiet=True)
        self.button = QPushButton()
        self._action: Callable[[], Any] | None = None
        self.button.clicked.connect(lambda: self._action() if self._action else None)
        for w in (self._title, self._detail):
            w.setAlignment(Qt.AlignmentFlag.AlignCenter)
        column.addStretch(2)
        column.addWidget(self._title)
        column.addWidget(self._detail)
        column.addWidget(self.button, 0, Qt.AlignmentFlag.AlignCenter)
        column.addStretch(3)
        self.addWidget(view)
        self.addWidget(page)

    def message(self) -> str:
        return "" if self.currentIndex() == 0 else self._title.text()

    def show_view(self) -> None:
        self.setCurrentIndex(0)

    def show_message(self, title: str, detail: str = "", button: str = "", action: Callable[[], Any] | None = None) -> None:
        self._title.setText(clean(title))
        self._detail.setText(clean(detail))
        self._detail.setVisible(bool(detail))
        self.button.setText(caption(button))
        self.button.setVisible(bool(button))
        self._action = action
        self.setCurrentIndex(1)

    def loading(self) -> None:
        self.show_message("Загружаю…")

    def failed(self, text: str, retry: Callable[[], Any] | None = None) -> None:
        self.show_message("Не удалось загрузить", text, "Повторить" if retry else "", retry)


# ---- lists ----

@dataclass(frozen=True)
class Row:
    key: Any
    title: str
    sub: str = ""
    chip: str = ""
    tone: str = "neutral"
    badge: str = ""  # a second chip, always in the security colour
    right: str = ""  # quiet text at the end of the second line
    header: bool = False
    data: Any = field(default=None, compare=False)

    def spoken(self) -> str:
        return ". ".join(x for x in (self.title, self.chip, self.badge, self.sub, self.right) if x)


ROW = Qt.ItemDataRole.UserRole


class RowModel(QAbstractListModel):
    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self.rows: list[Row] = []

    def rowCount(self, parent: Index = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index: Index, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or index.row() >= len(self.rows):
            return None
        row = self.rows[index.row()]
        if role == ROW:
            return row
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            return row.spoken()
        if role == Qt.ItemDataRole.ToolTipRole and not row.header:
            return tip("\n".join(x for x in (row.title, row.sub) if x))
        return None

    def flags(self, index: Index) -> Qt.ItemFlag:
        if index.isValid() and self.rows[index.row()].header:
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def set_rows(self, rows: Iterable[Row]) -> None:
        """Change only what differs, so that selection and scroll position survive a live update."""
        rows = list(rows)
        if self.rows and [r.key for r in rows[: len(self.rows)]] == [r.key for r in self.rows]:
            self._update(rows[: len(self.rows)])
            if len(rows) > len(self.rows):
                self.beginInsertRows(QModelIndex(), len(self.rows), len(rows) - 1)
                self.rows += rows[len(self.rows):]
                self.endInsertRows()
            return
        keep = {r.key for r in rows}
        for i in reversed(range(len(self.rows))):
            if self.rows[i].key not in keep:
                self.beginRemoveRows(QModelIndex(), i, i)
                del self.rows[i]
                self.endRemoveRows()
        for i, row in enumerate(rows):
            if i < len(self.rows) and self.rows[i].key == row.key:
                continue
            at = next((j for j in range(i, len(self.rows)) if self.rows[j].key == row.key), None)
            if at is None:
                self.beginInsertRows(QModelIndex(), i, i)
                self.rows.insert(i, row)
                self.endInsertRows()
            else:
                self.beginMoveRows(QModelIndex(), at, at, QModelIndex(), i)
                self.rows.insert(i, self.rows.pop(at))
                self.endMoveRows()
        self._update(rows)

    def _update(self, rows: list[Row]) -> None:
        for i, row in enumerate(rows):
            changed = row != self.rows[i]
            self.rows[i] = row  # `data` does not take part in the comparison
            if changed:
                self.dataChanged.emit(self.index(i), self.index(i))


class RowDelegate(QStyledItemDelegate):
    """Two lines: title with chips on the right, then quieter details."""

    PAD_X, PAD_Y = 10, 6

    def _fonts(self, base: QFont, row: Row) -> tuple[QFont, QFont]:
        title, sub = QFont(base), QFont(base)
        sub.setPointSizeF(max(base.pointSizeF() - 1, 7))
        if row.header:
            title = QFont(sub)
            title.setBold(True)
        return title, sub

    def sizeHint(self, option: QStyleOptionViewItem, index: Index) -> QSize:
        row: Row = index.data(ROW)
        title, sub = self._fonts(option.font, row)
        height = QFontMetrics(title).height() + 2 * self.PAD_Y
        if row.header:
            return QSize(60, height + 2)
        if row.sub or row.right:
            height += QFontMetrics(sub).height() + 2
        return QSize(60, height)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: Index) -> None:
        row: Row = index.data(ROW)
        view = option.widget
        painter.save()
        palette = option.palette
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        active = bool(option.state & QStyle.StateFlag.State_Active)
        if not row.header and view is not None:
            view.style().drawPrimitive(QStyle.PrimitiveElement.PE_PanelItemViewItem, option, painter, view)
        ink = palette.color(QPalette.ColorRole.Text)
        quiet = theme.dim(palette)
        if selected:
            group = QPalette.ColorGroup.Active if active else QPalette.ColorGroup.Inactive
            ink = quiet = palette.color(group, QPalette.ColorRole.HighlightedText)
        title_font, sub_font = self._fonts(option.font, row)
        area = option.rect.adjusted(self.PAD_X, self.PAD_Y, -self.PAD_X, -self.PAD_Y)
        metrics = QFontMetrics(title_font)
        flags = Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine

        right = area.right() + 1
        line = QRect(area.left(), area.top(), area.width(), metrics.height())
        for text, tone in ((row.chip, row.tone), (row.badge, "security")):
            if text:
                size = chip_size(option.font, text)
                box = QRect(right - size.width(), line.center().y() - size.height() // 2 + 1, size.width(), size.height())
                paint_chip(painter, box, option.font, palette, text, tone)
                right = box.left() - 6
        room = max(right - area.left(), 0)
        painter.setPen(quiet if row.header else ink)
        painter.setFont(title_font)
        if row.header:
            line = QRect(area.left(), area.bottom() - metrics.height(), area.width(), metrics.height())
        painter.drawText(QRect(line.left(), line.top(), room, line.height()), flags,
                         metrics.elidedText(row.title, Qt.TextElideMode.ElideRight, room))
        if row.sub or row.right:
            small = QFontMetrics(sub_font)
            below = QRect(area.left(), line.bottom() + 3, area.width(), small.height())
            painter.setFont(sub_font)
            painter.setPen(quiet)
            width = small.horizontalAdvance(row.right) if row.right else 0
            painter.drawText(below, flags | Qt.AlignmentFlag.AlignRight, row.right)
            room = below.width() - (width + 10 if width else 0)
            painter.drawText(QRect(below.left(), below.top(), room, below.height()), flags,
                             small.elidedText(row.sub, Qt.TextElideMode.ElideRight, room))
        painter.restore()


class RowList(QListView):
    """Keyboard-friendly list. `picked` follows the selection, `opened` is Enter or a double click."""

    picked = Signal(object)  # Row or None
    opened = Signal(object)

    def __init__(self, name: str) -> None:
        super().__init__()
        self.setAccessibleName(name)
        self._model = RowModel(self)
        self.setModel(self._model)
        self.setItemDelegate(RowDelegate(self))
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self._quiet = False
        self.selectionModel().currentChanged.connect(self._on_current)
        self.doubleClicked.connect(lambda index: self.opened.emit(index.data(ROW)))

    def rows(self) -> list[Row]:
        return self._model.rows

    def set_rows(self, rows: Iterable[Row]) -> None:
        """Keeps the selected key; `picked` is not emitted unless the selected row went away."""
        before = self.current()
        self._quiet = True
        self._model.set_rows(rows)
        self._quiet = False
        after = self.current()
        if before is not None and (after is None or after.key != before.key):
            if any(r.key == before.key for r in self.rows()):
                self.pick(before.key, silent=True)
            else:
                self.selectionModel().clear()
                self.picked.emit(None)

    def current(self) -> Row | None:
        index = self.selectionModel().currentIndex()
        return index.data(ROW) if index.isValid() and self.selectionModel().hasSelection() else None

    def pick(self, key: Any, silent: bool = False) -> bool:
        for i, row in enumerate(self.rows()):
            if row.key == key and not row.header:
                self._quiet = silent
                self.setCurrentIndex(self._model.index(i))
                self._quiet = False
                return True
        return False

    def unpick(self) -> None:
        self._quiet = True
        self.selectionModel().clear()
        self._quiet = False

    def _on_current(self, current: QModelIndex, previous: QModelIndex) -> None:
        if not self._quiet:
            self.picked.emit(current.data(ROW) if current.isValid() else None)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and (row := self.current()) is not None:
            self.opened.emit(row)
            return
        super().keyPressEvent(event)


# ---- long text ----

class TextView(QPlainTextEdit):
    """Read-only text of any size. Text is added in small portions between events, so the window stays responsive.

    `follow`: stay at the end while the reader is there; a reader who scrolled up is left alone.
    """

    BUDGET_S = 0.008  # per portion
    filled = Signal()
    unread_changed = Signal(int)

    def __init__(self, name: str, *, mono: bool = True, wrap: bool = False, diff: bool = False, follow: bool = False,
                 log: bool = False) -> None:
        super().__init__()
        self.setAccessibleName(name)
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.setLineWrapMode(
            QPlainTextEdit.LineWrapMode.WidgetWidth if wrap else QPlainTextEdit.LineWrapMode.NoWrap)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setTabChangesFocus(True)
        if mono:
            font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
            font.setPointSizeF(max(self.font().pointSizeF() - 0.5, 7))
            self.setFont(font)
            self.setTabStopDistance(4 * QFontMetrics(font).horizontalAdvance(" "))
        self.document().setDocumentMargin(8)
        self._diff, self._follow = diff, follow
        self._clean = log_text if log else clean
        self._waiting: deque[str] = deque()
        self._empty = True
        self._unread = 0
        self._timer = QTimer(self)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._portion)
        self.verticalScrollBar().valueChanged.connect(self._scrolled)

    def set_text(self, text: str) -> None:
        self.reset()
        self.add_lines(text.split("\n"))

    def reset(self) -> None:
        self._waiting.clear()
        self._timer.stop()
        self.clear()
        self._empty = True
        self._set_unread(0)

    def add_lines(self, lines: Iterable[str]) -> None:
        self._waiting.extend(lines)
        if self._waiting and not self._timer.isActive():
            self._portion()
            if self._waiting:
                self._timer.start()

    def busy(self) -> bool:
        return bool(self._waiting)

    def at_end(self) -> bool:
        bar = self.verticalScrollBar()
        return bar.value() >= bar.maximum()

    def to_end(self) -> None:
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
        self._set_unread(0)

    def _portion(self) -> None:
        end = time.perf_counter() + self.BUDGET_S
        stay = self._follow and self.at_end()
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.beginEditBlock()
        added = 0
        while self._waiting and time.perf_counter() < end:
            chunk: list[str] = []
            while self._waiting and len(chunk) < 100:
                chunk += split_long(self._clean(self._waiting.popleft()))
                added += 1
            text = "\n".join(chunk)
            cursor.insertText(text if self._empty else "\n" + text)
            self._empty = False
        cursor.endEditBlock()
        if stay:
            self.to_end()
        elif self._follow:
            self._set_unread(self._unread + added)
        if not self._waiting:
            self._timer.stop()
            self.filled.emit()

    def _scrolled(self) -> None:
        if self._unread and self.at_end():
            self._set_unread(0)

    def _set_unread(self, count: int) -> None:
        if count != self._unread:
            self._unread = count
            self.unread_changed.emit(count)

    def resizeEvent(self, event: Any) -> None:
        stay = self._follow and self.at_end()
        super().resizeEvent(event)
        if stay:
            self.to_end()

    def paintEvent(self, event: Any) -> None:
        if self._diff:  # only what is visible: a highlighter would walk the whole document
            painter = QPainter(self.viewport())
            block, offset = self.firstVisibleBlock(), self.contentOffset()
            while block.isValid():
                box = self.blockBoundingGeometry(block).translated(offset)
                if box.top() > self.viewport().height():
                    break
                text = block.text()
                fill: QColor | None = None
                if not text.startswith(("+++", "---")):
                    fill = theme.diff_fill(self.palette(), text[:1])
                if fill is not None:
                    painter.fillRect(QRect(0, int(box.top()), self.viewport().width(), int(box.height()) + 1), fill)
                block = block.next()
            painter.end()
        super().paintEvent(event)


class LiveLog(QWidget):
    """A following TextView with a way back to the end."""

    def __init__(self) -> None:
        super().__init__()
        self.view = TextView("Лог попытки", follow=True, log=True)
        self.jump = QToolButton()
        self.jump.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.jump.clicked.connect(self.view.to_end)
        self.jump.hide()
        self.view.unread_changed.connect(self._on_unread)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(self.view, 1)
        column.addWidget(self.jump)

    def _on_unread(self, count: int) -> None:
        self.jump.setText(f"↓ Новые строки: {count}")
        self.jump.setVisible(count > 0)


def panel(*items: QWidget | tuple[QWidget, int], margins: tuple[int, int, int, int] = (0, 0, 0, 0),
          spacing: int = 0, across: bool = False) -> QWidget:
    """A widget with a plain row or column layout; (widget, stretch) sets the stretch."""
    box = QWidget()
    layout = QHBoxLayout(box) if across else QVBoxLayout(box)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    for item in items:
        widget, stretch = item if isinstance(item, tuple) else (item, 0)
        layout.addWidget(widget, stretch)
    return box
