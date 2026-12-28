"""Everything that happened: commits, findings and crashes, with the full story of the chosen one."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import QCheckBox, QPushButton, QSplitter, QStackedWidget, QVBoxLayout, QWidget

from agent_orchestrator.api import protocol as p
from agent_orchestrator.models import AttributionKind, HistoryItem, HistoryKind

from . import text as t
from .bridge import Failure
from .details import AttemptView, CommitView, ErrorView, Requests, tabs
from .store import Store
from .widgets import GAP, Combo, Notice, Row, RowList, Stateful, panel

NEWS_MS = 400


def history_row(i: HistoryItem) -> Row:
    kind = t.HISTORY_KIND[i.kind]
    task = f"#{i.task_id} {t.one_line(i.task_title, 60)}"
    who = t.one_line(i.agent_name, 60) if i.agent_name else ""
    if i.kind == HistoryKind.commit:
        chip, tone = f"{kind} {i.ref[:7]}", "neutral"
        sub = [who, i.step.value, task]
    elif i.kind == HistoryKind.crash:
        chip, tone = f"✕ {kind}", "warn"
        sub = [i.step.value, who, task]
    else:
        severity = i.severity
        chip = t.SEVERITY[severity] if severity else kind
        tone = {"critical": "danger", "high": "danger", "medium": "warn"}.get(severity or "", "neutral")
        blamed = {AttributionKind.blame: f"внёс {who}" if who else "", AttributionKind.preexisting: "было до задачи"}
        sub = [t.place(i.file, i.line), blamed.get(i.attribution or AttributionKind.unknown, t.NO_CULPRIT), task]
    return Row(key=(i.kind.value, i.ref), title=t.one_line(i.title) or kind, full=t.full(i.title), chip=chip, tone=tone,
               badge="безопасность" if i.security else "", right=t.when(i.ts), sub=" · ".join(x for x in sub if x), data=i)


class HistoryPage(QWidget):
    open_task = Signal(int)

    def __init__(self, store: Store) -> None:
        super().__init__()
        self._store = store
        self._requests = Requests()
        self._cursor: str | None = None
        self._loading = False
        self._stale = True
        self._rows: list[Row] = []
        self._shown: dict[str, Any] | None = None  # the filters the rows were read with

        def combo(name: str) -> Combo:
            box = Combo()
            box.setAccessibleName(name)
            box.setSizeAdjustPolicy(Combo.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            box.setMinimumContentsLength(10)
            box.view().setTextElideMode(Qt.TextElideMode.ElideRight)
            return box

        self.project, self.task, self.agent, self.kind = (combo(x) for x in ("Проект", "Задача", "Агент", "Вид"))
        self.kind.addItem("Все виды", None)
        for kind, name in ((HistoryKind.commit, "Коммиты"), (HistoryKind.finding, "Замечания"),
                           (HistoryKind.crash, "Сбои")):
            self.kind.addItem(name, kind.value)
        self.security = QCheckBox("Безопасность")
        self.project.currentIndexChanged.connect(self._project_changed)
        for box in (self.task, self.agent, self.kind):
            box.currentIndexChanged.connect(self.reload)
        self.security.toggled.connect(self.reload)
        filters = panel((self.project, 2), (self.task, 3), (self.agent, 2), (self.kind, 2), self.security, across=True,
                        margins=(12, 8, 12, 8), spacing=GAP)

        self.news = Notice("info", "↻")
        self.news.add_button("Показать", self.reload)
        self.problem = Notice("warn", "!")
        self.problem.add_button("Повторить", self._more)
        self.list = RowList("История")
        self.list.picked.connect(self._pick)
        self.list.verticalScrollBar().valueChanged.connect(self._near_end)
        self.more = QPushButton("Показать ещё")
        self.more.clicked.connect(self._more)
        self.body = Stateful(panel((self.list, 1), self.more))

        bridge = store.bridge
        self.error, self.commit, self.attempt = ErrorView(bridge), CommitView(bridge), AttemptView(bridge)
        self.author = AttemptView(bridge)  # the attempt that made the chosen commit
        self.commit_pages = tabs((self.commit, "Diff"), (self.author, "Попытка"))
        self.commit_pages.currentChanged.connect(self._load_author)
        self.empty = Stateful(QWidget())
        self.empty.show_message("Выберите запись", "Здесь появятся коммит, diff, промпт и действия агента.")
        self.detail = QStackedWidget()
        for page in (self.empty, self.error, self.commit_pages, self.attempt):
            self.detail.addWidget(page)
        split = QSplitter()
        split.setChildrenCollapsible(False)
        split.addWidget(self.body)
        self.to_task = QPushButton()
        self.to_task.clicked.connect(self._open_task)
        self.to_task.hide()
        foot = panel(self.to_task, across=True, margins=(8, 4, 8, 6))
        foot.layout().addStretch(1)  # type: ignore[union-attr]
        split.addWidget(panel((self.detail, 1), foot))
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 3)
        split.setSizes([380, 520])
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        for w in (filters, self.news, self.problem):
            column.addWidget(w)
        column.addWidget(split, 1)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(NEWS_MS)
        self._timer.timeout.connect(self._look_for_news)
        self._news = Requests()
        self._project_choices()
        self._narrow_choices()
        store.projects_changed.connect(self._project_choices)
        store.agents_changed.connect(lambda _: self._narrow_choices())
        store.tasks_changed.connect(self._narrow_choices)
        store.attempt_changed.connect(lambda _: self._timer.start())
        store.link_changed.connect(self._on_link)

    # ---- filters ----

    def _choices(self, box: Combo, everything: str, items: list[tuple[str, Any]]) -> bool:
        """Refill keeping the choice; True if the choice had to be dropped."""
        now = [(box.itemText(i), box.itemData(i)) for i in range(box.count())]
        want = [(everything, None), *items]
        if now == want:
            return False
        chosen = box.currentData()
        with QSignalBlocker(box):
            box.clear()
            for name, value in want:
                box.addItem(name, value)
            at = box.findData(chosen) if chosen is not None else 0
            box.setCurrentIndex(max(at, 0))
        return at < 0

    def _project_choices(self) -> None:
        items = [(x.name, x.id) for x in self._store.projects.values()]
        if self._choices(self.project, "Все проекты", items):
            self._project_changed()

    def _narrow_choices(self) -> None:
        project_id = self.project.currentData()
        tasks = [(f"#{x.id} {t.one_line(x.title, 80)}", x.id) for x in reversed(self._store.tasks.values())
                 if project_id in (None, x.project_id)]
        names = sorted({a.name for pid, agents in self._store.agents.items() if project_id in (None, pid)
                        for a in agents})
        dropped = self._choices(self.task, "Все задачи", tasks)
        dropped |= self._choices(self.agent, "Все агенты", [(t.one_line(n, 60), n) for n in names])
        if dropped:
            self.reload()

    def _project_changed(self) -> None:
        self._narrow_choices()
        self.reload()

    def _filters(self) -> dict[str, Any]:
        found = {"project_id": self.project.currentData(), "task_id": self.task.currentData(),
                 "agent": self.agent.currentData(), "kind": self.kind.currentData(),
                 "security": True if self.security.isChecked() else None}
        return {k: v for k, v in found.items() if v is not None}

    # ---- loading ----

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if self._stale:
            self.reload()

    def _on_link(self) -> None:
        if not self._store.online:
            if not self._rows:
                self.body.show_message("Нет связи со службой", "История загрузится после подключения.")
        elif self._stale or not self._rows:
            self.reload()  # also applies a filter chosen while offline
        else:
            self._timer.start()
            self._refresh_detail()

    def reload(self) -> None:
        if not self.isVisible():
            self._stale = True
            return
        if not self._store.online:
            self._stale = True
            if not self._rows:
                self._on_link()
            else:
                self.problem.show_text("Нет связи: показано то, что загружено раньше, фильтр не применён.")
            return
        self._stale = False
        self.news.show_text("")
        self.problem.show_text("")
        self._news.drop()
        self._cursor = None
        self._loading = True
        filters = self._filters()
        if filters != self._shown:  # rows of other filters must not stand under these
            self._rows = []
            self.list.set_rows([])
            self.more.hide()
        self._shown = filters
        if not self._rows:
            self.body.loading()

        def ok(page: p.HistoryPage) -> None:
            self._rows = []
            self.list.verticalScrollBar().setValue(0)
            self._add(page)
            self._refresh_detail()

        self._requests.begin(self._store.bridge.request(
            self, p.HISTORY_LIST, filters, p.HistoryPage.model_validate, ok, self._failed_first))

    def _failed_first(self, failure: Failure) -> None:
        self._loading = False
        self._stale = True
        self._rows = []
        self.list.set_rows([])
        self.body.failed(failure.text, self.reload)

    def _add(self, page: p.HistoryPage) -> None:
        self._loading = False
        self._cursor = page.next_cursor
        self._rows += [history_row(i) for i in page.items]
        self.more.setVisible(self._cursor is not None)
        self.list.set_rows(self._rows)
        if self._rows:
            self.body.show_view()
        elif self._filters():
            self.body.show_message("Ничего не найдено", "Под выбранные фильтры записей нет.", "Сбросить фильтры", self.clear)
        else:
            self.body.show_message("История пуста", "Здесь появятся коммиты агентов, замечания и сбои.")

    def clear(self) -> None:
        for box in (self.project, self.task, self.agent, self.kind):
            with QSignalBlocker(box):
                box.setCurrentIndex(0)
        with QSignalBlocker(self.security):
            self.security.setChecked(False)
        self._project_changed()

    def _near_end(self) -> None:
        bar = self.list.verticalScrollBar()
        if bar.maximum() and bar.value() >= bar.maximum() - self.list.height() and not self.problem.text():
            self._more()

    def _more(self) -> None:
        if self._stale:
            self.reload()
            return
        if self._loading or self._cursor is None or not self._store.online:
            return
        self._loading = True
        self.problem.show_text("")

        def failed(failure: Failure) -> None:
            self._loading = False
            self.problem.show_text(f"Следующая страница не загрузилась: {failure.text}")

        self._requests.begin(self._store.bridge.request(
            self, p.HISTORY_LIST, {**self._filters(), "cursor": self._cursor}, p.HistoryPage.model_validate,
            self._add, failed))

    def _look_for_news(self) -> None:
        """Offer new entries instead of moving the list under the reader."""
        self._refresh_detail()
        if not self.isVisible() or not self._store.online or self._loading:
            return

        def ok(page: p.HistoryPage) -> None:
            if not page.items or self._loading:
                return
            top = history_row(page.items[0]).key
            if not self._rows:
                self.reload()
            elif top != self._rows[0].key:
                self.news.show_text("В истории есть новые записи.")

        self._news.begin(self._store.bridge.request(
            self, p.HISTORY_LIST, {**self._filters(), "limit": 1}, p.HistoryPage.model_validate, ok))

    # ---- the chosen entry ----

    def _pick(self, row: Row | None) -> None:
        self.to_task.setVisible(row is not None)
        if row is None:
            self.detail.setCurrentWidget(self.empty)
            return
        item: HistoryItem = row.data
        self.to_task.setText(f"Открыть задачу #{item.task_id}")
        self.to_task.setEnabled(item.task_id in self._store.tasks)
        if item.kind == HistoryKind.commit:
            self.detail.setCurrentWidget(self.commit_pages)
            self.commit.load(item.ref)
            self._load_author()
        elif item.kind == HistoryKind.finding:
            self.detail.setCurrentWidget(self.error)
            self.error.load(int(item.ref))
        else:
            self.detail.setCurrentWidget(self.attempt)
            self.attempt.load(int(item.ref))

    def _load_author(self) -> None:
        """How the commit came to be: the attempt with its prompt and actions, read once it is looked at."""
        row = self.list.current()
        if row is None or row.data.kind != HistoryKind.commit or self.commit_pages.currentWidget() is not self.author:
            return
        item: HistoryItem = row.data
        if self.author.attempt is None or self.author.attempt.id != item.attempt_id:
            self.author.load(item.attempt_id)

    def _refresh_detail(self) -> None:
        """A finding may have been fixed and an attempt finished since the detail was read."""
        row = self.list.current()
        if row is None or not self.isVisible() or not self._store.online:
            return
        item: HistoryItem = row.data
        if item.kind == HistoryKind.finding:
            self.error.load(int(item.ref), refresh=True)

    def _open_task(self) -> None:
        if (row := self.list.current()) is not None:
            self.open_task.emit(row.data.task_id)
