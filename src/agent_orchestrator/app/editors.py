"""Forms: a new task, a project, an agent. Not modal; the window keeps an edited form until it is saved or dropped."""

from __future__ import annotations

import re
from collections.abc import Callable, Hashable, Iterable
from typing import Any

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemDelegate, QAbstractItemView, QCheckBox, QFormLayout, QFrame, QGridLayout, QHeaderView, QLineEdit,
    QPlainTextEdit, QPushButton, QScrollArea, QStyledItemDelegate, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from agent_orchestrator.api import protocol as p
from agent_orchestrator.models import MANDATORY_STEPS, STAGE1_STEPS, STEP_ORDER, Agent, Check, Project, Role, Step, Task
from agent_orchestrator.textsafe import hidden_part

from . import text as t
from .bridge import Failure
from .store import Store
from .widgets import GAP, Combo, Notice, Rule, Spin, label, panel

READ_TOOLS = ("Read", "Grep", "Glob")
OTHER_TOOLS = ("WebFetch", "WebSearch")
WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash")  # the service refuses them to read-only roles
MODELS = ("claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-5-5", "claude-fable-5-2")  # the first is the default
BLANK = " \t"
NAME = re.compile(r"[a-z0-9][a-z0-9-]*")

SECURITY_AGENT_PROMPT = """\
Ты проверяешь безопасность изменений этого проекта.
Для каждого замечания укажи файл и строку, что именно может сделать атакующий и к чему он получит доступ.
Сообщай только о том, что можно показать на этом коде; предположения без сценария атаки не нужны.
Проверь в первую очередь, кто может выполнить действие, чьи данные он при этом видит и откуда приходят входные данные.
"""  # the scope of the check itself is fixed in the service; this text only adds to it


def lines_of(edit: QPlainTextEdit) -> list[str]:
    """Only spaces and tabs are trimmed: any other blank stays, so that it can be refused by name."""
    return [y for x in edit.toPlainText().split("\n") if (y := x.strip(BLANK))]


def line_of(edit: QLineEdit) -> str:
    return edit.text().strip(BLANK)


def hidden_problem(fields: Iterable[tuple[str, str]]) -> str:
    """Pasted settings may carry characters nobody sees; such a path protects nothing."""
    for name, text in fields:
        if shown := hidden_part(text):
            return f"Поле «{name}» содержит невидимые символы: {t.one_line(shown, 120)}. Удалите их."
    return ""


def text_box(name: str, rows: int, changed: Callable[[], None], hint: str = "") -> QPlainTextEdit:
    box = QPlainTextEdit()
    box.setAccessibleName(name)
    box.setPlaceholderText(hint)
    box.setTabChangesFocus(True)
    height = box.fontMetrics().lineSpacing() * rows + 16
    box.setMinimumHeight(height)
    box.setMaximumHeight(height if rows <= 3 else height * 2)
    box.textChanged.connect(changed)
    return box


class Editor(QWidget):
    """Common part: title, scrolling form, messages, save and drop buttons, and knowing whether it was edited."""

    changed = Signal()  # dirtiness or title
    touched = Signal()  # an edit was made
    closed = Signal(object)  # this editor: drop me
    saved = Signal(object, object)  # this editor and what the service returned
    key: Hashable = None  # what is edited; the window finds an open form by it
    place: tuple[int | None, int | None] = (None, None)  # project and agent to mark in the sidebar

    def __init__(self, store: Store, title: str, save_text: str = "Сохранить") -> None:
        super().__init__()
        self.store = store
        self.name = title
        self.title = label(title, bold=True, larger=2)
        self.hint = label(quiet=True, wrap=True)
        self.form = QFormLayout()
        self.form.setContentsMargins(12, 8, 12, 12)
        self.form.setVerticalSpacing(10)
        self.form.setHorizontalSpacing(12)
        self.form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        inner = QWidget()
        rows = QVBoxLayout(inner)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.addLayout(self.form)
        rows.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidget(inner)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.notice = Notice("danger", "✕")
        self.conflict = Notice("warn", "!")
        self.conflict.add_button("Загрузить заново", self.reload)
        self.conflict.add_button("Сохранить моё", lambda: self._save(force=True))
        self.save = QPushButton(save_text)
        self.save.clicked.connect(lambda: self._save(force=False))
        self.drop = QPushButton("Закрыть")
        self.drop.clicked.connect(lambda: self.closed.emit(self))
        self.why = label(quiet=True, wrap=True)
        foot = panel(self.save, self.drop, (self.why, 1), across=True, margins=(12, 8, 12, 8), spacing=GAP)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(panel(self.title, self.hint, margins=(12, 10, 12, 6), spacing=2))
        column.addWidget(scroll, 1)
        for w in (self.notice, self.conflict, Rule(), foot):
            column.addWidget(w)
        self._baseline: Any = None
        self._was_dirty = False
        self._busy = False
        store.link_changed.connect(self.refresh)

    # ---- for subclasses ----

    def value(self) -> Any:
        """Everything the form holds; compared to tell whether it was edited."""
        raise NotImplementedError

    def missing(self) -> str:
        """Why the form cannot be saved yet, or ''."""
        return ""

    def reload(self) -> None:
        """Take the saved state again, dropping the edits."""

    def submit(self, force: bool) -> None:
        raise NotImplementedError

    # ---- state ----

    def dirty(self) -> bool:
        return self._baseline is not None and self.value() != self._baseline

    def set_baseline(self, value: Any = None) -> None:
        self._baseline = self.value() if value is None else value
        self.refresh()

    def edited(self, *_: Any) -> None:
        self.notice.show_text("")
        self.refresh()
        self.touched.emit()

    def settle(self) -> None:
        """Take over text that is still being typed into a part of the form."""

    def refresh(self) -> None:
        dirty = self.dirty()
        why = "Нет связи со службой: правки останутся здесь." if not self.store.online else self.missing()
        self.save.setEnabled(not why and not self._busy and dirty)
        self.why.setText("Сохраняю…" if self._busy else why)
        self.drop.setText("Отменить правки" if dirty else "Закрыть")
        self.drop.setEnabled(not self._busy)  # what is on its way to the service cannot be taken back
        if dirty != self._was_dirty:
            self._was_dirty = dirty
            self.changed.emit()

    def _save(self, force: bool) -> None:
        self.settle()
        if self._busy or not self.store.online or self.missing():
            return
        self.notice.show_text("")
        self.conflict.show_text("")
        self._busy = True
        self.refresh()
        self.submit(force)

    def failed(self, failure: Failure) -> None:
        self._busy = False
        more = " Сохранилось ли, неизвестно: проверьте после подключения." if failure.unknown else ""
        self.notice.show_text(f"{failure.text}.{more}" if more else failure.text)
        self.refresh()

    def finish(self, sent: Any, result: Any) -> None:
        """`sent` is what was saved: anything typed since then stays an unsaved edit."""
        self._busy = False
        self.set_baseline(sent)
        self.saved.emit(self, result)


class NewTask(Editor):
    def __init__(self, store: Store, project_id: int | None) -> None:
        super().__init__(store, "Новая задача", "Поставить задачу")
        self.project = Combo()
        self.project.setAccessibleName("Проект")
        for x in store.projects.values():
            self.project.addItem(x.name, x.id)
        self.choose_project(project_id)
        self.name_edit = QLineEdit()
        self.name_edit.setAccessibleName("Название")
        self.about = text_box("Описание", 6, self.edited, "Что сделать и зачем. Агент видит только этот текст и критерии.")
        self.criteria = text_box("Критерии приёмки", 5, self.edited, "По одному на строку, например:\nПустой список возвращает 200 и []")
        self.form.addRow(label("Проект"), self.project)
        self.form.addRow(label("Название"), self.name_edit)
        self.form.addRow(label("Описание"), self.about)
        self.form.addRow(label("Критерии приёмки"), self.criteria)
        self.name_edit.textChanged.connect(self.edited)
        self.project.currentIndexChanged.connect(self.refresh)
        self.set_baseline()

    def choose_project(self, project_id: int | None) -> None:
        self.project.setCurrentIndex(max(self.project.findData(project_id), 0))

    def value(self) -> Any:
        return self.name_edit.text(), self.about.toPlainText(), self.criteria.toPlainText()

    def missing(self) -> str:
        if self.project.currentData() is None:
            return "Сначала добавьте проект."
        lacks = [name for name, there in (("название", self.name_edit.text().strip()),
                                          ("хотя бы один критерий приёмки", lines_of(self.criteria))) if not there]
        return f"Нужно указать {' и '.join(lacks)}." if lacks else ""

    def submit(self, force: bool) -> None:
        sent = self.value()
        self.store.bridge.request(
            self, p.TASK_ADD,
            {"project_id": self.project.currentData(), "title": self.name_edit.text().strip(),
             "description": self.about.toPlainText(), "acceptance_criteria": lines_of(self.criteria)},
            lambda r: Task.model_validate(r["task"]), lambda task: self.finish(sent, task), self.failed)


class CellDelegate(QStyledItemDelegate):
    """Tells which cell is being typed into: that text is an edit before it reaches the table."""

    typed = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.editor: QLineEdit | None = None
        self.cell = (-1, -1)

    def createEditor(self, parent: QWidget, option: Any, index: Any) -> QWidget:
        self.editor, self.cell = QLineEdit(parent), (index.row(), index.column())
        self.editor.setFrame(False)
        self.editor.textEdited.connect(self.typed)
        return self.editor

    def destroyEditor(self, editor: QWidget, index: Any) -> None:
        if editor is self.editor:
            self.editor = None
        super().destroyEditor(editor, index)
        self.typed.emit()  # Escape takes the typed text back


class ChecksTable(QWidget):
    changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.table = QTableWidget(0, 3)
        self.table.setAccessibleName("Проверки")
        self.table.setHorizontalHeaderLabels(["Имя", "Команда", "Таймаут, с"])
        head = self.table.horizontalHeader()
        head.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        head.setHighlightSections(False)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setTabKeyNavigation(False)
        self.table.setFixedHeight(130)
        self.table.itemChanged.connect(lambda _: self.changed.emit())
        self.cells = CellDelegate(self.table)
        self.cells.typed.connect(self.changed)
        self.table.setItemDelegate(self.cells)
        self.add, self.remove = QPushButton("Добавить"), QPushButton("Удалить")
        self.up, self.down = QPushButton("Выше"), QPushButton("Ниже")
        self.add.clicked.connect(self._add)
        self.remove.clicked.connect(self._remove)
        self.up.clicked.connect(lambda: self._move(-1))
        self.down.clicked.connect(lambda: self._move(1))
        buttons = panel(self.add, self.remove, self.up, self.down, across=True, spacing=6)
        buttons.layout().addStretch(1)  # type: ignore[union-attr]
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(6)
        column.addWidget(self.table)
        column.addWidget(buttons)

    def settle(self, keep: bool = True) -> None:
        """Close the open cell; `keep` puts its text into the table."""
        editor = self.cells.editor
        if editor is not None:
            if keep:
                self.cells.commitData.emit(editor)
            self.cells.closeEditor.emit(editor, QAbstractItemDelegate.EndEditHint.NoHint)

    def rows(self) -> list[tuple[str, str, str]]:
        """What the table shows, the text in an open cell included."""
        def cell(row: int, column: int) -> str:
            if self.cells.editor is not None and self.cells.cell == (row, column):
                return line_of(self.cells.editor)
            item = self.table.item(row, column)
            return item.text().strip(BLANK) if item else ""

        return [(cell(i, 0), cell(i, 1), cell(i, 2)) for i in range(self.table.rowCount())]

    def set_rows(self, rows: list[tuple[str, str, str]]) -> None:
        self.settle(keep=False)  # the callers have read its text, or replace it
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    self.table.setItem(i, j, QTableWidgetItem(value))
        self.changed.emit()

    def problem(self) -> str:
        for name, command, timeout in self.rows():
            if not name or not command:
                return "У каждой проверки должны быть имя и команда."
            if not timeout.isdecimal() or not int(timeout):
                return f"Таймаут проверки «{t.one_line(name, 40)}» должен быть целым числом секунд больше нуля."
        return ""

    def _add(self) -> None:
        self.set_rows([*self.rows(), ("", "", "600")])
        row = self.table.rowCount() - 1
        self.table.setCurrentCell(row, 0)
        self.table.editItem(self.table.item(row, 0))

    def _remove(self) -> None:
        row, rows = self.table.currentRow(), self.rows()
        if row >= 0:
            del rows[row]
            self.set_rows(rows)

    def _move(self, by: int) -> None:
        row, rows = self.table.currentRow(), self.rows()
        if row >= 0 and 0 <= row + by < len(rows):
            rows.insert(row + by, rows.pop(row))
            self.set_rows(rows)
            self.table.setCurrentCell(row + by, 0)


GONE = "Проекта больше нет в службе: сохранить нельзя."


class ProjectEditor(Editor):
    def __init__(self, store: Store, project: Project | None) -> None:
        super().__init__(store, f"Проект {project.name}" if project else "Новый проект")
        self.project_id = project.id if project else None
        self._project = project  # as last read from the service
        self._checks: list[tuple[str, str, str]] | None = None if project else []  # None: not known yet
        self._loading = False
        self._gone = False  # deleted or archived while the form was open

        def line(name: str, hint: str = "") -> QLineEdit:
            edit = QLineEdit()
            edit.setAccessibleName(name)
            edit.setPlaceholderText(hint)
            edit.textChanged.connect(self.edited)
            self.form.addRow(label(name), edit)
            return edit

        self.name_edit = line("Имя", "cloud-emulator")
        self.repo = line("Репозиторий", "владелец/имя")
        self.remote = line("Адрес git", "https://github.com/владелец/имя.git")
        self.branch = line("Базовая ветка")
        self.steps: dict[Step, QCheckBox] = {}
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        for i, step in enumerate(STEP_ORDER):
            box = QCheckBox(step.value)
            box.toggled.connect(self.edited)
            self.steps[step] = box
            grid.addWidget(box, i // 4, i % 4)
        steps = QWidget()
        steps.setLayout(grid)
        self.form.addRow(label("Шаги"), panel(
            steps, label("DEV, CHECKS, REVIEW, SECURITY и PUBLISH обязательны. TESTS и QA пока не поддерживаются.",
                         quiet=True, wrap=True), spacing=2))
        self.returns = Spin()
        self.returns.setAccessibleName("Возвратов в DEV")
        self.returns.setRange(0, 99)
        self.returns.valueChanged.connect(self.edited)
        self.returns.setMaximumWidth(90)
        self.form.addRow(label("Возвратов в DEV"), self.returns)
        self.checks = ChecksTable()
        self.checks.changed.connect(self.edited)
        self.checks_state = Notice("warn", "!")
        self.checks_state.add_button("Повторить", self._load)
        self.form.addRow(label("Проверки"), panel(self.checks_state, self.checks, spacing=4))
        self.protected = text_box("Защищённые пути", 3, self.edited, "По одному на строку: Makefile, .github/*")
        self.unprotected = Notice("warn", "!")
        self.form.addRow(label("Защищённые пути"), panel(self.protected, self.unprotected, spacing=4))
        self.sandbox = text_box("Пути песочницы", 3, self.edited, "По одному на строку: ~/.local/bin/uv")
        self.form.addRow(label("Пути песочницы"), panel(self.sandbox, label(
            "Инструменты проекта, видимые агентам и проверкам только на чтение.", quiet=True, wrap=True), spacing=2))
        self.exceptions = text_box("Исключения поиска секретов", 3, self.edited, "По одному на строку")
        self.form.addRow(label("Исключения секретов"), panel(self.exceptions, label(
            "Ложные срабатывания поиска. Токены самой службы исключить нельзя.", quiet=True, wrap=True), spacing=2))
        self.channel = line("Канал Telegram", "-1001234567890")
        self._fill(project or Project.model_construct(name="", repo="", remote_url=""), self._checks or [])
        self.set_baseline()
        store.projects_changed.connect(self._outside)
        if project is not None:
            self._load()

    # ---- the form ----

    def value(self) -> Any:
        return {
            "name": line_of(self.name_edit), "repo": line_of(self.repo),
            "remote_url": line_of(self.remote), "base_branch": line_of(self.branch),
            "enabled_steps": [s for s in STEP_ORDER if self.steps[s].isChecked()],
            "max_returns": self.returns.value(), "protected_paths": lines_of(self.protected),
            "sandbox_ro_paths": lines_of(self.sandbox), "secret_exceptions": lines_of(self.exceptions),
            "notify_channel": line_of(self.channel) or None, "checks": self.checks.rows(),
        }

    def _fill(self, x: Project, checks: list[tuple[str, str, str]]) -> None:
        for edit, text in ((self.name_edit, x.name), (self.repo, x.repo), (self.remote, x.remote_url),
                           (self.branch, x.base_branch), (self.channel, x.notify_channel or "")):
            edit.setText(text)
            edit.setCursorPosition(0)
        for step, box in self.steps.items():
            box.setChecked(step in x.enabled_steps)
            # An unsupported step that is already on may be switched off, never on.
            box.setEnabled(step not in MANDATORY_STEPS and (step in STAGE1_STEPS or step in x.enabled_steps))
        self.returns.setValue(x.max_returns)
        for box, items in ((self.protected, x.protected_paths), (self.sandbox, x.sandbox_ro_paths),
                           (self.exceptions, x.secret_exceptions)):
            box.setPlainText("\n".join(items))
        self.checks.set_rows(checks)

    def settle(self) -> None:
        self.checks.settle()

    def missing(self) -> str:
        if self._gone:
            return GONE
        if self._checks is None:
            return "Сохранить можно после загрузки проверок."
        if hidden := hidden_problem([
            ("Имя", line_of(self.name_edit)), ("Репозиторий", line_of(self.repo)), ("Адрес git", line_of(self.remote)),
            ("Базовая ветка", line_of(self.branch)), *(("Проверки", x) for row in self.checks.rows() for x in row),
            *(("Защищённые пути", x) for x in lines_of(self.protected)),
            *(("Пути песочницы", x) for x in lines_of(self.sandbox)),
            *(("Исключения секретов", x) for x in lines_of(self.exceptions)), ("Канал Telegram", line_of(self.channel)),
        ]):
            return hidden
        if not NAME.fullmatch(line_of(self.name_edit)):
            return "Имя: строчные латинские буквы, цифры и дефис."
        for edit, what in ((self.repo, "репозиторий"), (self.remote, "адрес git"), (self.branch, "базовую ветку")):
            if not line_of(edit):
                return f"Нужно указать {what}."
        old = [s.value for s in (Step.TESTS, Step.QA) if self.steps[s].isChecked()]
        if old:
            return f"Снимите {' и '.join(old)}: служба такой проект не сохранит."
        return self.checks.problem()

    def refresh(self) -> None:
        self.unprotected.show_text("" if lines_of(self.protected) else (
            "Список пуст: агент DEV может изменить тесты и скрипты, которые запускает CHECKS."))
        self.checks.setEnabled(self._checks is not None)
        super().refresh()
        if self._checks is None and not self._gone and self.store.online and not self._loading and not self.checks_state.text():
            self._load()  # the connection is back

    # ---- loading ----

    async def _fetch(self, session: Any) -> tuple[Project | None, list[tuple[str, str, str]]]:
        projects = (await session.call(p.PROJECT_LIST))["projects"]
        project = next((Project.model_validate(x) for x in projects if x["id"] == self.project_id), None)
        if project is None:
            return None, []
        checks = [Check.model_validate(x) for x in
                  (await session.call(p.CHECK_LIST, project_id=self.project_id))["checks"]]
        return project, [(c.name, c.command, str(c.timeout_s)) for c in checks]

    def _load(self) -> None:
        self._loading = True
        self.checks_state.show_text("")

        def ok(result: tuple[Project | None, list[tuple[str, str, str]]]) -> None:
            self._loading = False
            project, checks = result
            if project is None:
                self._gone = True
                self.failed(Failure(GONE))
                return
            self._gone = False
            if self.dirty():  # only the checks were not editable yet
                self._checks = checks
                base = dict(self._baseline, checks=checks)
                self.checks.set_rows(checks)
                self.set_baseline(base)
            else:
                self._project, self._checks = project, checks
                self._fill(project, checks)
                self.set_baseline()

        def failed(failure: Failure) -> None:
            self._loading = False
            if self._checks is None:
                self.checks_state.show_text(f"Проверки не загрузились: {failure.text}")
            else:
                self.failed(failure)
            if not self.store.online:
                self.checks_state.show_text("")  # refresh() asks again after reconnecting
            self.refresh()

        self.store.bridge.run(self, self._fetch, ok, failed)

    def reload(self) -> None:
        self.conflict.show_text("")
        self.set_baseline()  # nothing here is worth keeping any more
        self._load()

    def _outside(self) -> None:
        """The project list was read again: an untouched form follows it, an edited one is left alone."""
        now = self.store.projects.get(self.project_id or -1)
        if now is not None and now != self._project and not self.dirty() and not self._busy and not self._loading:
            self._load()

    # ---- saving ----

    def submit(self, force: bool) -> None:
        sent = self.value()
        known, known_checks = self._project, self._checks

        async def work(session: Any) -> Project | None:
            current = None
            if self.project_id is not None:
                current, checks = await self._fetch(session)
                if current is None:
                    raise p.ApiError(p.NOT_FOUND, "Проекта больше нет в службе")
                if not force and (current != known or checks != known_checks):
                    return None
            fields = {k: v for k, v in sent.items() if k != "checks"}
            project = Project(**{**(current.model_dump() if current else {}), **fields})
            rows = [Check(project_id=project.id or 0, position=i, name=name, command=command, timeout_s=int(timeout))
                    for i, (name, command, timeout) in enumerate(sent["checks"])]
            reply = await session.call(p.PROJECT_SAVE, project=project.model_dump(mode="json"),
                                       checks=[c.model_dump(mode="json") for c in rows])
            return Project.model_validate(reply["project"])

        def ok(project: Project | None) -> None:
            if project is None:
                self._busy = False
                self.conflict.show_text("Пока вы правили, проект изменился в службе. «Сохранить моё» заменит его целиком.")
                self.refresh()
                return
            self.project_id, self._project, self._checks = project.id, project, sent["checks"]
            self.name = f"Проект {project.name}"
            self.title.setText(self.name)
            self.finish(sent, project)

        self.store.bridge.run(self, work, ok, self.failed)


class AgentEditor(Editor):
    def __init__(self, store: Store, project_id: int, agent: Agent | None, role: Role | None = None) -> None:
        """`role` presets a new agent; security comes with a ready prompt."""
        super().__init__(store, f"Агент {t.one_line(agent.name, 60)}" if agent else "Новый агент")
        self.project_id = project_id
        self._agent = agent
        self._parked: set[str] | None = None  # write tools to give back when the role may have them again
        self.hint.setText(f"Проект {store.project_name(project_id)}. Изменения действуют со следующей попытки.")
        self.name_edit = QLineEdit()
        self.role = Combo()
        for r in Role:
            self.role.addItem(f"{r.value}: {t.ROLE[r]}", r)
        self.model = Combo()
        self.model.setEditable(True)
        self.model.setSizeAdjustPolicy(Combo.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        used = {a.model for agents in store.agents.values() for a in agents}
        self.model.addItems([*MODELS, *sorted(used - set(MODELS))])
        self.active = QCheckBox("Работает в проекте")
        self.replaces = label(quiet=True, wrap=True)
        self.timeout = Spin()
        self.timeout.setRange(1, 24 * 60)
        self.timeout.setSuffix(" мин")
        self.timeout.setMaximumWidth(120)
        self.tools: dict[str, QCheckBox] = {}
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        for i, name in enumerate((*READ_TOOLS, *OTHER_TOOLS, *WRITE_TOOLS)):
            box = QCheckBox(name)
            box.toggled.connect(self.edited)
            self.tools[name] = box
            grid.addWidget(box, i // 3, i % 3)
        tools = QWidget()
        tools.setLayout(grid)
        self.other = QLineEdit()
        self.other.setPlaceholderText("другие, через запятую")
        self.tools_note = label(quiet=True, wrap=True)
        self.denied = QLineEdit()
        self.denied.setPlaceholderText("через запятую")
        self.prompt = text_box("Промпт", 12, self.edited, "Как агенту работать в этом проекте")
        for name, field in (
            ("Имя", self.name_edit), ("Роль", self.role), ("Модель", self.model),
            ("Состояние", panel(self.active, self.replaces, spacing=2)), ("Таймаут", self.timeout),
            ("Инструменты", panel(tools, self.other, self.tools_note, spacing=4)), ("Запрещены", self.denied),
            ("Промпт", self.prompt),
        ):
            field.setAccessibleName(name)
            self.form.addRow(label(name), field)
        for edit in (self.name_edit, self.other, self.denied):
            edit.textChanged.connect(self.edited)
        self.model.editTextChanged.connect(self.edited)
        self.active.toggled.connect(self.edited)
        self.timeout.valueChanged.connect(self.edited)
        self.role.currentIndexChanged.connect(self._role_changed)
        self._fill(agent)
        self.set_baseline()
        if agent is None and role is not None:
            self.role.setCurrentIndex(self.role.findData(role))  # a preset is an edit: it is worth saving
            self.name_edit.setText(role.value)
            if role == Role.security:
                self.prompt.setPlainText(SECURITY_AGENT_PROMPT)
                self.hint.setText("Промпт готов к работе. Можно дописать, где в проекте проверяются права и какие данные "
                                  "личные.")
        store.agents_changed.connect(self._outside)

    def _fill(self, a: Agent | None) -> None:
        a = a or Agent(project_id=self.project_id, name="", role=Role.dev, model=MODELS[0], prompt="",
                       allowed_tools=[*READ_TOOLS, "Edit", "Write", "Bash"])
        self._seconds = a.timeout_s
        self._parked = None
        self.name_edit.setText(a.name)
        self.role.setCurrentIndex(self.role.findData(a.role))
        self.model.setEditText(a.model)
        self.active.setChecked(a.active)
        self.timeout.setValue(max(round(a.timeout_s / 60), 1))
        for name, box in self.tools.items():
            box.setChecked(name in a.allowed_tools)
        self.other.setText(", ".join(x for x in a.allowed_tools if x not in self.tools))
        self.denied.setText(", ".join(a.disallowed_tools))
        self.prompt.setPlainText(a.prompt)
        self._parked = None
        self._role_changed()

    def _role(self) -> Role:
        return Role(self.role.currentData())  # Qt hands a StrEnum back as a plain str

    def _role_changed(self) -> None:
        read_only = self._role().read_only
        if read_only and self._parked is None:
            self._parked = {n for n in WRITE_TOOLS if self.tools[n].isChecked()}
        for name in WRITE_TOOLS:
            box = self.tools[name]
            box.setEnabled(not read_only)
            if read_only:
                box.setChecked(False)
            elif self._parked is not None:
                box.setChecked(name in self._parked)
        if not read_only:
            self._parked = None
        self.tools_note.setText("Этой роли запись и Bash запрещены." if read_only else "")
        self.edited()

    @staticmethod
    def _split(edit: QLineEdit) -> list[str]:
        return [y for x in edit.text().split(",") if (y := x.strip(BLANK))]

    def _timeout_s(self) -> int:
        """A saved value that is not a whole number of minutes survives an untouched field."""
        same = max(round(self._seconds / 60), 1) == self.timeout.value()
        return self._seconds if same else self.timeout.value() * 60

    def value(self) -> Any:
        return {
            "name": line_of(self.name_edit), "role": self._role(),
            "model": self.model.currentText().strip(BLANK), "active": self.active.isChecked(),
            "timeout_s": self._timeout_s(), "prompt": self.prompt.toPlainText(),
            "allowed_tools": [n for n, box in self.tools.items() if box.isChecked()] + self._split(self.other),
            "disallowed_tools": self._split(self.denied),
        }

    def missing(self) -> str:
        lacks = [name for name, there in (("имя", self.name_edit.text().strip()),
                                          ("модель", self.model.currentText().strip()),
                                          ("промпт", self.prompt.toPlainText().strip())) if not there]
        if lacks:
            return f"Нужно указать {', '.join(lacks)}."
        if hidden := hidden_problem([
            ("Имя", line_of(self.name_edit)), ("Модель", self.model.currentText().strip(BLANK)),
            ("Инструменты", ", ".join(self._split(self.other))), ("Запрещены", ", ".join(self._split(self.denied))),
        ]):
            return hidden
        forbidden = [x for x in self._split(self.other) if x.split("(")[0] in WRITE_TOOLS]
        if self._role().read_only and forbidden:
            return f"Этой роли нельзя дать {', '.join(forbidden)}."
        return ""

    def refresh(self) -> None:
        role = self._role()
        mine = self._agent.id if self._agent else None
        others = [a.name for a in self.store.agents.get(self.project_id, [])
                  if a.active and a.role == role and a.id != mine]
        self.replaces.setText(
            f"Заменит агента {t.one_line(', '.join(others), 100)}: на роль работает один."
            if others and self.active.isChecked() else "")
        super().refresh()

    def _outside(self, project_id: int) -> None:
        if project_id != self.project_id or self._agent is None or self._busy:
            return
        now = next((a for a in self.store.agents[project_id] if a.id == self._agent.id), None)
        if now is not None and now != self._agent and not self.dirty():
            self._agent = now
            self._fill(now)
            self.set_baseline()
        else:
            self.refresh()

    def reload(self) -> None:
        self.conflict.show_text("")
        self.set_baseline()
        self._agent = self._agent.model_copy(update={"model": ""}) if self._agent else None  # never equals the saved one
        self.store.reload_agents(self.project_id)

    def submit(self, force: bool) -> None:
        sent, known = self.value(), self._agent
        base = {"project_id": self.project_id}

        async def work(session: Any) -> Agent | None:
            fields = dict(base)
            if known is not None:
                agents = (await session.call(p.AGENT_LIST, project_id=self.project_id))["agents"]
                now = next((Agent.model_validate(a) for a in agents if a["id"] == known.id), None)
                if now is None:
                    raise p.ApiError(p.NOT_FOUND, "Агента больше нет в службе")
                if now != known and not force:
                    return None
                fields = now.model_dump()
            agent = Agent(**{**fields, **sent})
            return Agent.model_validate(
                (await session.call(p.AGENT_SAVE, agent=agent.model_dump(mode="json")))["agent"])

        def ok(agent: Agent | None) -> None:
            if agent is None:
                self._busy = False
                self.conflict.show_text("Пока вы правили, агент изменился в службе. «Сохранить моё» заменит его целиком.")
                self.refresh()
                return
            self._agent, self._seconds = agent, agent.timeout_s
            self.name = f"Агент {t.one_line(agent.name, 60)}"
            self.title.setText(self.name)
            self.finish(sent, agent)

        self.store.bridge.run(self, work, ok, self.failed)
