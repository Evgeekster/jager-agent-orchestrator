"""Read-only views of one commit, attempt or error; shared by the task card and the history."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QCheckBox, QPushButton, QSplitter, QTabWidget, QVBoxLayout, QWidget

from agent_orchestrator.api import protocol as p
from agent_orchestrator.models import (
    AttemptDetail, AttemptEvent, AttemptStatus, AttributionKind, CommitDetail, CommitFile, ErrorContext, ErrorReport, EventKind,
    Outcome, Step,
)

from . import text as t
from .bridge import Bridge, Call, Failure
from .widgets import (
    GAP, Chip, Elided, Notice, Row, RowList, Stateful, TextView, caption, label, panel,
)

NOT_RECORDED_WHY = "Попытка была до появления истории."
PURGED_WHY = "Действия агента хранятся 30 дней; у старых попыток их не было вовсе."
INCOMPLETE = "Действия этой попытки записаны не полностью: часть ленты отсутствует."
BASH_NOTE = "Правки через Bash не называют файл: они видны только в полной ленте."
TAIL = 30


def severity_chip(e: ErrorReport) -> tuple[str, str]:
    tone = {"critical": "danger", "high": "danger", "medium": "warn", "low": "neutral"}[e.severity.value]
    return t.SEVERITY[e.severity], tone


def is_security(e: ErrorReport) -> bool:
    return e.attempt_step == Step.SECURITY or e.category is not None


def tabs(*pages: tuple[QWidget, str]) -> QTabWidget:
    box = QTabWidget()
    box.setDocumentMode(True)
    for page, name in pages:
        box.addTab(page, caption(name))
    return box


class Requests:
    """At most one live request per view: a newer one replaces the answer still on its way."""

    def __init__(self) -> None:
        self._call: Call | None = None

    def begin(self, call: Call) -> None:
        self.drop()
        self._call = call

    def drop(self) -> None:
        if self._call is not None:
            self._call.cancel()
            self._call = None


class EventsView(QWidget):
    """The agent's actions: a list with the full content of the chosen one below."""

    def __init__(self, bridge: Bridge) -> None:
        super().__init__()
        self._bridge = bridge
        self._requests = Requests()
        self._attempt_id: int | None = None
        self._file: str | None = None
        self._next = 0
        self._loading = False
        self._ended = False
        self._running = False  # the attempt may still add actions
        self._again = False
        self._untouched = False
        self.rows: list[Row] = []
        self.only_file = QCheckBox()
        self.only_file.toggled.connect(self._refilter)
        self.note = label(wrap=True, quiet=True)
        self.list = RowList("Действия агента")
        self.payload = TextView("Содержимое действия", wrap=True)
        self.more = QPushButton("Показать ещё")
        self.more.clicked.connect(self._check_new)
        self.list.picked.connect(self._pick)
        self.list.verticalScrollBar().valueChanged.connect(self._near_end)
        split = QSplitter(Qt.Orientation.Vertical)
        split.setChildrenCollapsible(False)
        split.addWidget(panel((self.list, 1), self.more))
        split.addWidget(self.payload)
        split.setSizes([200, 160])
        self.body = Stateful(split)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        self.head = panel(self.only_file, self.note, margins=(10, 6, 10, 6), spacing=2)
        column.addWidget(self.head)
        column.addWidget(self.body, 1)

    def show_message(self, title: str, detail: str = "") -> None:
        self._requests.drop()
        self._attempt_id = None
        self.head.hide()
        self.body.show_message(title, detail)

    def show_attempt(self, attempt_id: int, file: str | None = None, running: bool = False,
                     incomplete: bool = False, untouched: bool = False) -> None:
        """The whole feed, or with `file` the actions on it and a switch to the whole feed.

        `incomplete`: the recording has gaps. `untouched`: the attempt's commit is known not to change `file`.
        """
        self._untouched = untouched
        self._attempt_id, self._file, self._running = attempt_id, file, running
        with QSignalBlocker(self.only_file):
            self.only_file.setChecked(file is not None)
        self.only_file.setText(caption(f"Только {t.one_line(file, 80)}") if file else "")
        self.only_file.setVisible(file is not None)
        self.note.setText("\n".join(x for x in (INCOMPLETE if incomplete else "", BASH_NOTE if file else "") if x))
        self.head.setVisible(file is not None or incomplete)
        self._restart()

    def set_running(self, running: bool) -> None:
        """Once the attempt is over, fetch what it added since the last read."""
        if self._attempt_id is not None and running != self._running:
            self._running = running
            self._check_new()

    def _check_new(self) -> None:
        self._ended = False
        self._again = self._loading  # the answer on its way may be older than this request
        self._load()

    def _refilter(self) -> None:
        if self._attempt_id is not None:
            self._restart()

    def _restart(self) -> None:
        self._next, self._loading, self._ended, self._again = 0, False, False, False
        self.rows = []
        self.list.set_rows([])
        self.payload.reset()
        self.body.loading()
        self._load()

    def _load(self) -> None:
        if self._attempt_id is None or self._loading or self._ended:
            return
        self._loading = True
        attempt_id, start = self._attempt_id, self._next
        file = self._file if self.only_file.isChecked() else None
        self._requests.begin(self._bridge.run(
            self, lambda s: s.events_page(attempt_id, start, file), self._loaded, self._failed))

    def _failed(self, failure: Failure) -> None:
        self._loading = False
        if self.rows:
            self.more.setText("Не загрузилось. Повторить")
        else:
            self.body.failed(failure.text, self._load)

    def _loaded(self, page: p.EventPage) -> None:
        self._loading = False
        self._next = page.next_seq
        self._ended = not page.events
        self.more.setText("Проверить новые" if self._ended else "Показать ещё")
        self.more.setVisible(not self._ended or self._running)
        self.rows += [event_row(e) for e in page.events]
        if not self.rows:
            if self._file and self.only_file.isChecked():
                self.body.show_message(
                    "Действий с этим файлом нет", "Коммит не менял этот файл." if self._untouched else BASH_NOTE, "Вся лента попытки",
                    lambda: self.only_file.setChecked(False))
            elif self._running:
                self.body.show_message("Действий пока нет", "Попытка ещё идёт.", "Проверить новые", self._check_new)
            else:
                self.body.show_message(t.NOT_RECORDED, PURGED_WHY)
            if self._again:
                self._check_new()
            return
        self.list.set_rows(self.rows)
        self.body.show_view()
        if self.list.current() is None:
            self.list.pick(self.rows[0].key)
        if self._again:
            self._check_new()
        elif not self._ended and len(page.events) < p.EVENTS_READ_DEFAULT_LIMIT:
            self._load()  # a short page is usually the last one: find out now instead of offering more

    def _near_end(self) -> None:
        bar = self.list.verticalScrollBar()
        if bar.maximum() and bar.value() >= bar.maximum() - self.list.height():
            self._load()

    def _pick(self, row: Row | None) -> None:
        if row is None:
            self.payload.reset()
            return
        event: AttemptEvent = row.data
        body = t.payload_text(event.payload) if event.kind == EventKind.tool_use else event.payload
        note = "[Обрезано при записи: показано только начало]\n" if event.truncated else ""
        if is_service_note(event):
            note += "[Заметка службы, не текст агента]\n"
        self.payload.set_text(note + body)


def is_service_note(e: AttemptEvent) -> bool:
    """The service's own remark in the feed, such as "recording stopped"; agents have no tool of that name."""
    return e.kind == EventKind.text and e.tool == "orchestrator"


def event_row(e: AttemptEvent) -> Row:
    if is_service_note(e):
        return Row(key=e.seq, title="Заметка службы", sub=t.one_line(e.payload, 200), right=t.clock(e.ts),
                   chip="не от агента", tone="info", data=e)
    name = t.EVENT_KIND[e.kind] + (f" {t.one_line(e.tool, 60)}" if e.tool else "")
    body = t.payload_text(e.payload[:2000]) if e.kind == EventKind.tool_use else e.payload
    return Row(
        key=e.seq, title=name + (f"  {t.one_line(e.file, 200)}" if e.file else ""), sub=t.one_line(body, 200),
        right=t.clock(e.ts), chip="обрезано" if e.truncated else "", tone="warn", data=e)


def omitted(model: Any, field: str) -> int:
    """How many entries the service left out of a long list; an older service does not say."""
    return getattr(model, field, 0) or 0


def file_text(f: CommitFile) -> str:
    if f.added is None and f.deleted is None:
        return "двоичный"
    return f"+{f.added or 0} −{f.deleted or 0}"


class CommitView(QWidget):
    def __init__(self, bridge: Bridge) -> None:
        super().__init__()
        self._bridge = bridge
        self._requests = Requests()
        self.commit: CommitDetail | None = None
        self.title = label(bold=True, wrap=True, selectable=True)
        self.info = label(quiet=True, wrap=True, selectable=True)
        self.files = RowList("Файлы коммита")
        self.files.picked.connect(self._to_file)
        self.cut = Notice("warn", "!")
        self.diff = TextView("Diff", diff=True)
        self.split = QSplitter(Qt.Orientation.Vertical)
        self.split.setChildrenCollapsible(False)
        self.split.addWidget(self.files)
        self.split.addWidget(self.diff)
        self.split.setStretchFactor(1, 1)
        self.body = Stateful(panel(
            panel(self.title, self.info, margins=(10, 8, 10, 6), spacing=2), self.cut, (self.split, 1)))
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(self.body)

    def show_message(self, title: str, detail: str = "") -> None:
        self._requests.drop()
        self.commit = None
        self.body.show_message(title, detail)

    def load(self, sha: str) -> None:
        if self.commit is not None and self.commit.sha == sha:
            return  # a commit never changes
        self.commit = None
        self.body.loading()

        def failed(failure: Failure) -> None:
            if failure.code == p.NOT_FOUND:
                self.body.show_message(t.NOT_RECORDED, "Коммит сделан до появления истории.")
            else:
                self.body.failed(failure.text, lambda: self.load(sha))

        self._requests.begin(self._bridge.request(
            self, p.COMMIT_GET, {"sha": sha}, CommitDetail.model_validate, self.show_commit, failed))

    def show_commit(self, c: CommitDetail) -> None:
        self._requests.drop()
        self.commit = c
        more = omitted(c, "files_omitted")
        self.title.setText(t.one_line(c.subject))
        self.info.setText(f"{c.sha[:10]} · {t.one_line(c.agent_name, 60)} · {t.when(c.created_at)} · "
                          + t.plural(len(c.files) + more, "файл", "файла", "файлов"))
        self.files.set_rows([Row(key=f.path, title=t.one_line(f.path), chip=file_text(f)) for f in c.files]
                            + ([Row(key=None, title=f"ещё {more}", header=True)] if more else []))
        self.files.unpick()
        self.files.setVisible(len(c.files) > 1 or more > 0)
        shown = min(len(c.files), 4)
        height = self.files.sizeHintForRow(0) * shown + 4 if c.files else 0
        self.split.setSizes([height, 400])
        self.cut.show_text("Diff обрезан при записи: сохранено только начало." if c.diff_truncated else "")
        self.diff.setPlaceholderText("В коммите нет текстовых изменений")
        self.diff.reset()
        if c.diff:
            self.diff.set_text(c.diff)
        self.body.show_view()

    def _to_file(self, row: Row | None) -> None:
        if row is None:
            return
        found = self.diff.document().find(t.clean(f"diff --git a/{row.key} b/{row.key}"))
        if not found.isNull():
            self.diff.verticalScrollBar().setValue(found.block().blockNumber())


def attempt_line(a: AttemptDetail) -> str:
    snapshot = a.agent_snapshot
    parts = [t.when(a.started_at)]
    if a.finished_at is not None:
        parts.append(t.lasted(a.finished_at - a.started_at))
    if snapshot is not None:
        parts = [t.one_line(snapshot.name, 60), t.one_line(snapshot.model, 60), *parts]
    if a.cost_usd:
        parts.append(t.money(a.cost_usd))
    return " · ".join(parts)


def finding_text(e: ErrorReport) -> str:
    where = t.place(e.file, e.line)
    return f"[{t.SEVERITY[e.severity]}] {e.title}" + (f"  {where}" if where else "") + f"\n{e.scenario}"


def attempt_text(a: AttemptDetail) -> str:
    out = []
    if a.error:
        out.append("СБОЙ\n" + a.error)
    if a.summary:
        out.append("ИТОГ\n" + a.summary)
    if a.prompt is None:
        out.append(f"ВХОДНЫЕ ЗАМЕЧАНИЯ\n{t.NOT_RECORDED}" if a.step == Step.DEV else "")
    elif a.input_findings:
        out.append("ВХОДНЫЕ ЗАМЕЧАНИЯ\n" + "\n\n".join(finding_text(e) for e in a.input_findings)
                   + (f"\n\nещё {more}" if (more := omitted(a, "input_findings_omitted")) else ""))
    return "\n\n".join(x for x in out if x)


class PromptView(Stateful):
    def __init__(self) -> None:
        self.text = TextView("Промпт", wrap=True)
        super().__init__(self.text)

    def show_prompt(self, a: AttemptDetail) -> None:
        if a.prompt is None:
            why = NOT_RECORDED_WHY if a.agent_snapshot else "На этом шаге агента нет: работает сама служба."
            self.show_message(t.NOT_RECORDED, why)
        else:
            self.text.set_text(a.prompt)
            self.show_view()


class AttemptView(QWidget):
    def __init__(self, bridge: Bridge) -> None:
        super().__init__()
        self._bridge = bridge
        self._requests, self._tail = Requests(), Requests()
        self.attempt: AttemptDetail | None = None
        self.name = Elided(bold=True)
        self.chip = Chip()
        self.info = label(quiet=True, wrap=True, selectable=True)
        self.outcome = TextView("Итог попытки", wrap=True, mono=False)
        self.outcome.setPlaceholderText("Итог не записан")
        self.prompt = PromptView()
        self.events = EventsView(bridge)
        self.pages = tabs((self.outcome, "Итог"), (self.prompt, "Промпт"), (self.events, "Действия"))
        self.pages.currentChanged.connect(self._lazy)
        self.body = Stateful(panel(
            panel(panel((self.name, 1), self.chip, across=True, spacing=GAP), self.info, margins=(10, 8, 10, 6),
                  spacing=2), (self.pages, 1)))
        self._events_for: int | None = None
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(self.body)

    def show_message(self, title: str, detail: str = "") -> None:
        self._requests.drop()
        self._tail.drop()
        self.attempt = None
        self.body.show_message(title, detail)

    def load(self, attempt_id: int, refresh: bool = False) -> None:
        if not refresh:
            self.attempt = None
            self._tail.drop()
            self.body.loading()

        def failed(failure: Failure) -> None:
            if self.attempt is None:
                self.body.failed(failure.text, lambda: self.load(attempt_id))

        self._requests.begin(self._bridge.request(
            self, p.ATTEMPT_GET, {"attempt_id": attempt_id}, AttemptDetail.model_validate, self.show_attempt, failed))

    def show_attempt(self, a: AttemptDetail) -> None:
        before, self.attempt = self.attempt, a
        if before is not None and before == a:
            return
        assert a.id is not None
        _, word, tone = t.attempt_result(a.status, a.outcome)
        self.name.setText(t.attempt_name(a.step, a.number))
        self.chip.set(word, tone)
        self.info.setText(attempt_line(a))
        self.outcome.set_text(attempt_text(a))
        if before is None or before.id != a.id or before.prompt != a.prompt:
            self.prompt.show_prompt(a)
            self._events_for = None
        self.body.show_view()
        self._lazy()
        if a.outcome == Outcome.crash:
            attempt_id = a.id
            self._tail.begin(self._bridge.run(
                self, lambda s: s.last_events(attempt_id, TAIL), self._show_tail,
                lambda f: self._append(f"ПОСЛЕДНИЕ ДЕЙСТВИЯ ПЕРЕД СБОЕМ\nНе загрузились: {f.text}")))

    def _append(self, text: str) -> None:
        empty = not self.outcome.toPlainText() and not self.outcome.busy()
        self.outcome.add_lines((text if empty else "\n" + text).split("\n"))

    def _show_tail(self, events: list[AttemptEvent]) -> None:
        body = "\n".join(f"{t.clock(e.ts)}  {(r := event_row(e)).title}  {r.sub}" for e in events)
        self._append("ПОСЛЕДНИЕ ДЕЙСТВИЯ ПЕРЕД СБОЕМ\n" + (body or t.NOT_RECORDED))

    def _lazy(self) -> None:
        a = self.attempt
        if a is None:
            return
        running = a.status == AttemptStatus.running
        if self._events_for == a.id:
            self.events.set_running(running)
            return
        if self.pages.currentWidget() is not self.events:
            return
        self._events_for = a.id
        if a.agent_snapshot is None:
            self.events.show_message("Действий нет", "На этом шаге агента нет: работает сама служба.")
        else:
            assert a.id is not None
            self.events.show_attempt(a.id, running=running)


class ErrorView(QWidget):
    """error -> commit and diff -> attempt and prompt -> actions."""

    open_task = Signal(int)

    def __init__(self, bridge: Bridge) -> None:
        super().__init__()
        self._bridge = bridge
        self._requests = Requests()
        self.finding_id: int | None = None
        self.context: ErrorContext | None = None
        self.title = label(bold=True, wrap=True, selectable=True)
        self.severity, self.badge, self.status = Chip(), Chip(), Chip()
        self.where = Elided()
        self.found = label(quiet=True, wrap=True)
        self.culprit = label(wrap=True, selectable=True)
        self.summary = TextView("Суть ошибки", wrap=True, mono=False)
        self.commit = CommitView(bridge)
        self.prompt = PromptView()
        self.events = EventsView(bridge)
        self.pages = tabs((self.summary, "Суть"), (self.commit, "Diff"), (self.prompt, "Промпт"),
                          (self.events, "Действия"))
        self.pages.currentChanged.connect(self._lazy)
        self._events_shown = False
        chips = panel(self.severity, self.badge, self.status, (self.where, 1), across=True, spacing=6)
        self.body = Stateful(panel(
            panel(self.title, chips, self.culprit, self.found, margins=(10, 8, 10, 6), spacing=4), (self.pages, 1)))
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(self.body)

    def show_message(self, title: str, detail: str = "") -> None:
        self._requests.drop()
        self.finding_id = self.context = None
        self.body.show_message(title, detail)

    def load(self, finding_id: int, refresh: bool = False) -> None:
        if not (refresh and finding_id == self.finding_id and self.context is not None):
            self.context = None
            self.body.loading()
        self.finding_id = finding_id

        def failed(failure: Failure) -> None:
            if self.context is None:
                self.body.failed(failure.text, lambda: self.load(finding_id))

        self._requests.begin(self._bridge.request(
            self, p.ERROR_CONTEXT, {"finding_id": finding_id}, ErrorContext.model_validate, self.show_context, failed))

    def show_context(self, c: ErrorContext) -> None:
        before, self.context = self.context, c
        if before == c:
            return
        e = c.error
        self.title.setText(t.one_line(e.title))
        self.severity.set(*severity_chip(e))
        category = f"безопасность: {t.one_line(e.category, 30)}" if e.category else "безопасность"
        self.badge.set(category if is_security(e) else "", "security")
        self.status.set(t.FINDING_STATUS[e.status], "ok" if e.status.value == "fixed" else "neutral")
        self.where.setText(t.place(e.file, e.line) or "место не указано")
        self.culprit.setText(t.culprit(e))
        finder = t.one_line(e.attempt_agent_name, 60) if e.attempt_agent_name else "служба"
        self.found.setText(f"Нашёл: {finder} · {t.attempt_name(e.attempt_step, e.attempt_number)} · "
                           f"задача #{e.task_id} {t.one_line(e.task_title, 80)}")
        parts = ["СЦЕНАРИЙ\n" + e.scenario]
        if e.snippet:
            parts.append("СТРОКА КОДА\n" + e.snippet)
        if e.detail:
            parts.append("ПОДРОБНОСТИ\n" + e.detail)
        self.summary.set_text("\n\n".join(parts))

        nobody = t.NO_CULPRIT.capitalize()
        why = ("Строка существовала до задачи." if e.attribution == AttributionKind.preexisting
               else "Замечание не удалось связать с коммитом.")
        if c.commit is not None:
            self.commit.show_commit(c.commit)
        elif c.introduced_by is not None:
            self.commit.show_message(t.NOT_RECORDED, "Коммит сделан до появления истории.")
        else:
            self.commit.show_message(nobody, why)
        self._events_shown = False
        if c.introduced_by is None:
            self.prompt.show_message(nobody, why)
        else:
            self.prompt.show_prompt(c.introduced_by)
        self.pages.setTabText(1, "Проверенный diff" if e.attribution == AttributionKind.checked_commit else "Diff")
        self._nobody = (nobody, why)
        self.body.show_view()
        self._lazy()

    def _lazy(self) -> None:
        c = self.context
        if c is None or self._events_shown or self.pages.currentWidget() is not self.events:
            return
        self._events_shown = True
        if c.introduced_by is None:
            self.events.show_message(*self._nobody)
        elif not c.events_recorded:
            self.events.show_message(t.NOT_RECORDED, PURGED_WHY)
        else:
            assert c.introduced_by.id is not None
            untouched = (c.error.attribution == AttributionKind.checked_commit and c.commit is not None
                         and not omitted(c.commit, "files_omitted")
                         and c.error.file not in [f.path for f in c.commit.files])
            self.events.show_attempt(c.introduced_by.id, c.error.file, untouched=untouched,
                                     incomplete=bool(omitted(c, "events_incomplete")))


Loader = Callable[[Any], None]


class ListDetail(QSplitter):
    """A list with the chosen item below; the first item is chosen once the page is actually looked at."""

    def __init__(self, items: RowList, detail: QWidget, load: Loader, empty: tuple[str, str]) -> None:
        super().__init__(Qt.Orientation.Vertical)
        self.items, self.detail, self._load, self._empty = items, detail, load, empty
        self.setChildrenCollapsible(False)
        self.top = Stateful(items)
        self.addWidget(self.top)
        self.addWidget(detail)
        self.setStretchFactor(1, 1)
        self.setSizes([150, 330])
        items.setMinimumHeight(100)
        items.picked.connect(self._picked)

    def reset(self) -> None:
        self.items.set_rows([])
        self.detail.show_message("")  # type: ignore[attr-defined]
        self.detail.hide()
        self.top.loading()

    def set_rows(self, rows: list[Row]) -> None:
        self.items.set_rows(rows)
        if rows:
            self.top.show_view()
        else:
            self.top.show_message(*self._empty)
        self.detail.setVisible(bool(rows))
        self.choose_first()

    def choose_first(self) -> None:
        if self.isVisible() and self.items.current() is None:
            first = next((r for r in self.items.rows() if not r.header), None)
            if first is not None:
                self.items.pick(first.key)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self.choose_first()

    def _picked(self, row: Row | None) -> None:
        if row is not None:
            self._load(row.key)
