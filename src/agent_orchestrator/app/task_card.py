"""One task: where it is in the pipeline, why it stopped, its log, errors, commits and attempts."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from PySide6.QtCore import QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QMessageBox, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from agent_orchestrator.api import protocol as p
from agent_orchestrator.models import (
    Attempt, AttemptStatus, CommitRecord, ErrorReport, FindingStatus, LogLine, LogStream, Step, Task, TaskState, utcnow,
)

from . import text as t
from . import theme
from .bridge import Failure
from .details import AttemptView, CommitView, ErrorView, ListDetail, Requests, is_security, severity_chip, tabs
from .steps import doubts, doubts_text, missing_text, pipeline, waits_for_network
from .store import Store
from .widgets import (
    GAP, Chip, Combo, Elided, LiveLog, Notice, Part, Row, RowList, Sections, ServiceRow, Stateful, caption, chip_size, label, paint_chip,
    panel,
)

LOG_KEPT_AT_LEAST = timedelta(days=1)  # how long exactly is a setting of the service
REFRESH_MS = 150  # a step's end changes the task and the attempt at once: ask the service one time

ACTION = {p.TASK_STOP: "остановить", p.TASK_RESUME: "продолжить", p.TASK_RETRY: "повторить"}

Confirm = Callable[[QWidget, str, str, str, Callable[[], None]], None]


def confirm(parent: QWidget, title: str, text: str, action: str, accepted: Callable[[], None]) -> None:
    """The only modal dialog of the app: it guards a running step."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setWindowTitle(title)
    box.setText(text)
    yes = box.addButton(caption(action), QMessageBox.ButtonRole.AcceptRole)
    no = box.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(no)
    box.setEscapeButton(no)
    box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    box.buttonClicked.connect(lambda button: accepted() if button is yes else None)
    box.open()


def task_chip(task: Task, running: bool) -> tuple[str, str]:
    """(text, tone) of the state, the same in the list and in the card."""
    if task.state == TaskState.BLOCKED:
        return t.STATE[task.state], "danger"
    if task.state == TaskState.HUMAN:
        return t.STATE[task.state], "ok"
    if task.paused:
        return "на паузе", "warn"
    if waits_for_network(task, running):
        return "ждёт сеть", "warn"
    if task.state == TaskState.QUEUED:
        return t.STATE[task.state], "neutral"
    return (f"● {task.state.value}", "info") if running else (task.state.value, "neutral")


class PipelineBar(QWidget):
    """Steps in order; wraps to a second line when the window is narrow."""

    ARROW = 16

    def __init__(self) -> None:
        super().__init__()
        self._steps: list[tuple[Step, str, str, str]] = []
        policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def set_steps(self, steps: list[tuple[Step, str, str, str]]) -> None:
        if steps != self._steps:
            self._steps = steps
            self.setAccessibleName("Шаги: " + ", ".join(f"{s.value} {word}" for s, _, _, word in steps))
            self.updateGeometry()
            self.update()

    def _boxes(self, width: int) -> list[tuple[QRect, str, str]]:
        out, x, y = [], 0, 0
        for i, (step, sign, tone, _) in enumerate(self._steps):
            text = f"{sign} {step.value}" if sign else step.value
            size = chip_size(self.font(), text)
            if x and x + self.ARROW + size.width() > width:
                x, y = 0, y + size.height() + 5
            if i and x:
                x += self.ARROW
            out.append((QRect(x, y, size.width(), size.height()), text, tone))
            x += size.width()
        return out

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        boxes = self._boxes(width)
        return boxes[-1][0].bottom() + 1 if boxes else chip_size(self.font(), "DEV").height()

    def sizeHint(self) -> QSize:
        return QSize(300, self.heightForWidth(max(self.width(), 300)))

    def minimumSizeHint(self) -> QSize:
        return QSize(100, chip_size(self.font(), "DEV").height())

    def paintEvent(self, event: Any) -> None:
        painter = QPainter(self)
        for i, (box, text, tone) in enumerate(self._boxes(self.width())):
            if i and box.left():
                painter.setPen(theme.dim(self.palette()))
                painter.drawText(QRect(box.left() - self.ARROW, box.top(), self.ARROW, box.height()),
                                 Qt.AlignmentFlag.AlignCenter, "›")
            paint_chip(painter, box, self.font(), self.palette(), text, tone)


def log_rows(line: LogLine) -> list[str]:
    """The rows of one record. Only the first has a time: the others cannot pass for records of their own."""
    mark = {LogStream.stdout: " ", LogStream.stderr: "!", LogStream.system: "•"}[line.stream]
    first, *rest = line.text.replace("\r\n", "\n").split("\n")
    rows = [f"{t.clock(line.ts)} {mark} {first}", *(f"         ┆ {x}" for x in rest)]
    return [ServiceRow(x) for x in rows] if line.stream == LogStream.system else rows


def error_row(e: ErrorReport) -> Row:
    chip, tone = severity_chip(e)
    if e.status == FindingStatus.fixed:
        tone = "neutral"
    return Row(
        key=e.finding_id, title=t.title(e.title), full=t.full(e.title), chip=chip, tone=tone,
        badge="безопасность" if is_security(e) else "", right=t.FINDING_STATUS[e.status],
        sub=" · ".join(x for x in (t.place(e.file, e.line), t.culprit(e)) if x), data=e)


def commit_row(c: CommitRecord) -> Row:
    return Row(key=c.sha, title=t.title(c.subject), full=t.full(c.subject), chip=c.sha[:7], right=t.when(c.created_at),
               sub=f"{t.one_line(c.agent_name, 60)} · " + ", ".join(t.path(f.path, 80) for f in c.files[:4])
               + (" и другие" if len(c.files) + c.files_omitted > 4 else ""))


def attempt_row(a: Attempt) -> Row:
    sign, word, tone = t.attempt_result(a.status, a.outcome)
    snapshot = a.agent_snapshot
    who = f"{t.one_line(snapshot.name, 40)} · {t.one_line(snapshot.model, 60)}" if snapshot else "служба"
    note = a.error or a.summary
    return Row(key=a.id, title=t.attempt_name(a.step, a.number), chip=f"{sign} {word}", tone=tone,
               sub=who + (f" · {t.one_line(note, 200)}" if note else ""),
               right=" ".join(x for x in (t.money(a.cost_usd) if a.cost_usd else "", t.when(a.started_at)) if x))


class TaskLog(QWidget):
    """Log of the latest attempt by default; of a chosen one after a choice."""

    def __init__(self, store: Store) -> None:
        super().__init__()
        self._store = store
        self._requests = Requests()
        self._latest: int | None = None
        self._ended = False
        self._started: dict[int | None, datetime] = {}
        self.attempt_id: int | None = None
        self.choice = Combo()
        self.choice.setAccessibleName("Попытка")
        self.choice.setSizeAdjustPolicy(Combo.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.choice.setMinimumContentsLength(32)
        self.choice.activated.connect(self._follow_choice)
        self.state = label(quiet=True)
        self.log = LiveLog()
        self.body = Stateful(self.log)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(panel(self.choice, (self.state, 1), across=True, margins=(10, 6, 10, 6), spacing=GAP))
        column.addWidget(self.body, 1)
        store.link_changed.connect(self._show_state)

    def reset(self) -> None:
        self._requests.drop()
        self.attempt_id = self._latest = None
        self.choice.clear()
        self.state.setText("")
        self.log.view.reset()
        self.body.loading()

    def set_attempts(self, attempts: list[Attempt]) -> None:
        if not attempts:
            self.body.show_message("Попыток ещё нет", "Лог появится, когда служба начнёт первый шаг.")
            return
        chosen = self.choice.currentData()
        names = [f"{t.attempt_name(a.step, a.number)}, {t.attempt_result(a.status, a.outcome)[1]}" for a in attempts]
        self._latest = attempts[-1].id
        self._started = {a.id: a.started_at for a in attempts}
        items = [(f"Последняя: {names[-1]}", None), *reversed([(name, a.id) for a, name in zip(attempts, names)])]
        if items != [(self.choice.itemText(i), self.choice.itemData(i)) for i in range(self.choice.count())]:
            self.choice.clear()
            for name, attempt_id in items:
                self.choice.addItem(name, attempt_id)
            self.choice.setCurrentIndex(max(self.choice.findData(chosen), 0) if chosen is not None else 0)
        self._follow_choice()

    def _show_state(self) -> None:
        if self.attempt_id is not None:
            self.state.setText("закончен" if self._ended else "обновляется" if self._store.online
                               else "нет связи: дочитаю после подключения")

    def _follow_choice(self) -> None:
        chosen = self.choice.currentData()
        attempt_id = chosen if chosen is not None else self._latest
        if attempt_id is not None and attempt_id != self.attempt_id:
            self._open(attempt_id)

    def _open(self, attempt_id: int) -> None:
        self.attempt_id = attempt_id
        self.log.view.reset()
        self.log.view.setPlaceholderText("Жду строк…")
        self.body.show_view()
        self._ended = False
        self._show_state()

        def done() -> None:
            self._ended = True
            self._show_state()
            started = self._started.get(attempt_id)
            recent = started is not None and utcnow() - started < LOG_KEPT_AT_LEAST
            self.log.view.setPlaceholderText("Лог пуст" if recent else "Лог пуст или удалён: он хранится 30 дней")

        def failed(failure: Failure) -> None:
            self._ended = True
            self.state.setText("")
            self.body.failed(failure.text, lambda: self._open(attempt_id))

        self._requests.begin(self._store.bridge.follow(
            self, attempt_id, log_rows, self.log.view.add_lines, done, failed))


class TaskCard(QWidget):
    new_agent = Signal(int, object)  # project id and the Role it has no agent for
    failed_unseen = Signal(int, str)  # an action failed for a task that is not on screen any more

    def __init__(self, store: Store, open_url: Callable[[str], None], ask: Confirm = confirm) -> None:
        super().__init__()
        self._store = store
        self._open_url = open_url
        self._ask = ask
        self._requests = Requests()
        self._acting: set[int] = set()  # tasks with an action in flight
        self._failures: dict[int, str] = {}  # task id -> why its last action failed
        self._load_problem = ""
        self.task_id: int | None = None
        self.detail: p.TaskDetail | None = None
        bridge = store.bridge

        self.title = Elided(bold=True, larger=2)
        self.chip = Chip()
        self.info = Elided()
        self.steps = PipelineBar()
        self.reason = Notice("danger", "✕")
        self.waiting = Notice("warn", "…")
        self.no_agent = Notice("security", "!")
        self.create_agent = self.no_agent.add_button("Создать агента", self._new_agent)
        self.problem = Notice("warn", "!")
        self.problem.add_button("Скрыть", self._hide_problem)
        self.unproven = Notice("warn", "!")
        self.bad_link = Notice("warn", "!")
        self.stop = QPushButton("Остановить")
        self.resume = QPushButton("Продолжить")
        self.retry = QPushButton("Повторить")
        self.pr = QPushButton("Открыть PR")
        self.stop.clicked.connect(self._stop)
        self.resume.clicked.connect(lambda: self._act(p.TASK_RESUME))
        self.retry.clicked.connect(lambda: self._act(p.TASK_RETRY))
        self.pr.clicked.connect(self._open_pr)
        buttons = panel(self.stop, self.resume, self.retry, self.pr, across=True, spacing=6)
        buttons.layout().addStretch(1)  # type: ignore[union-attr]

        self.log = TaskLog(store)
        errors, commits, attempts = ErrorView(bridge), CommitView(bridge), AttemptView(bridge)
        self.error_view, self.commit_view, self.attempt_view = errors, commits, attempts
        self.errors = ListDetail(RowList("Ошибки"), errors, errors.load,
                                 ("Ошибок нет", "Замечания проверок, ревью и безопасности появятся здесь."))
        self.commits = ListDetail(RowList("Коммиты"), commits, commits.load,
                                  ("Коммитов нет", "Их делает служба после каждой удачной попытки DEV."))
        self.attempts = ListDetail(RowList("Попытки"), attempts, attempts.load,
                                   ("Попыток ещё нет", "Задача ждёт своей очереди."))
        self.brief = Sections("Задание не загружено")
        self.pages = tabs((self.log, "Лог"), (self.errors, "Ошибки"), (self.commits, "Коммиты"),
                          (self.attempts, "Попытки"), (self.brief, "Задание"))
        head = panel(panel((self.title, 1), self.chip, across=True, spacing=GAP), self.info, self.steps, buttons,
                     margins=(12, 10, 12, 8), spacing=7)
        self.body = Stateful(panel(
            head, self.reason, self.waiting, self.unproven, self.bad_link, self.no_agent, self.problem, (self.pages, 1)))
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(self.body)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self._load)
        store.link_changed.connect(self._on_link)
        store.task_changed.connect(self._on_task)
        store.tasks_changed.connect(self._on_tasks)
        store.attempt_changed.connect(lambda a: self._later() if a.task_id == self.task_id else None)
        store.running_changed.connect(self._refresh_head)
        store.projects_changed.connect(self._refresh_head)
        store.agents_changed.connect(lambda _: self._refresh_head())
        self.close_task()

    # ---- choosing ----

    def close_task(self) -> None:
        self._requests.drop()
        self.task_id, self.detail = None, None
        self.log.reset()
        self.body.show_message("Выберите задачу", "Здесь появятся её шаги, лог, ошибки и коммиты.")

    def show_task(self, task_id: int) -> None:
        if task_id == self.task_id:
            return
        self.task_id, self.detail = task_id, None
        self._load_problem = ""
        self.log.reset()
        for page in (self.errors, self.commits, self.attempts):
            page.reset()
        self._counts("", 0, 0)
        self._refresh_head()
        self.body.show_view()
        self._load()

    def _task(self) -> Task | None:
        return self._store.tasks.get(self.task_id) if self.task_id is not None else None

    def _on_tasks(self) -> None:
        if self.task_id is not None and self._store.loaded and self._task() is None:
            gone = self.task_id
            self.close_task()
            self.body.show_message(f"Задачи #{gone} больше нет в службе", "Выберите другую задачу в списке.")

    def _new_agent(self) -> None:
        task = self._task()
        if task is not None and (lacks := self._store.missing_roles(task.project_id, task)):
            self.new_agent.emit(task.project_id, lacks[0][1])

    # ---- loading ----

    def _later(self) -> None:
        self._timer.start()

    def _on_task(self, task_id: int) -> None:
        if task_id == self.task_id:
            self._refresh_head()
            self._later()

    def _on_link(self) -> None:
        self._refresh_head()
        if self._store.online and self.task_id is not None:
            self._later()

    def _load(self) -> None:
        if self.task_id is None:
            return
        task_id = self.task_id

        async def work(s: Any) -> tuple[p.TaskDetail, list[ErrorReport], int, list[CommitRecord]]:
            detail = p.TaskDetail.model_validate(await s.call(p.TASK_GET, task_id=task_id))
            reply = await s.call(p.TASK_ERRORS, task_id=task_id)
            errors = [ErrorReport.model_validate(x) for x in reply["errors"]]
            commits = [CommitRecord.model_validate(x)
                       for x in (await s.call(p.COMMIT_LIST, task_id=task_id))["commits"]]
            return detail, errors, reply["omitted"], commits

        self._requests.begin(self._store.bridge.run(self, work, lambda r: self._loaded(*r), self._failed))

    def _failed(self, failure: Failure) -> None:
        if self.detail is None:  # otherwise the data already shown stays readable
            self.body.failed(failure.text, self._reload)
        elif self._store.online:
            self._load_problem = f"Карточка не обновилась: {failure.text}"
            self._show_problem()

    def _reload(self) -> None:
        self.body.show_view()
        self._load()

    def _loaded(self, detail: p.TaskDetail, errors: list[ErrorReport], more: int,
                commits: list[CommitRecord]) -> None:
        before, self.detail = self.detail, detail
        self._load_problem = ""
        self._store.put_task(detail.task)
        self._refresh_head()  # the marks of the steps come from the attempts
        self.body.show_view()
        errors.sort(key=lambda e: e.status != FindingStatus.open)
        open_errors = len(detail.open_findings) + detail.open_findings_omitted
        self._counts(f"{open_errors} из {len(errors) + more}" if errors else "", len(commits), len(detail.attempts))
        self.log.set_attempts(detail.attempts)
        self.errors.set_rows([error_row(e) for e in errors] + (
            [Row(key="omitted", title=f"ещё {more}, менее важные", header=True)] if more else []))
        self.commits.set_rows([commit_row(c) for c in reversed(commits)])
        self.attempts.set_rows([attempt_row(a) for a in reversed(detail.attempts)])
        if before is not None:  # the chosen attempt or error may have changed under the reader
            old = {a.id: a for a in before.attempts}
            row = self.attempts.items.current()
            now = next((a for a in detail.attempts if row is not None and a.id == row.key), None)
            if now is not None and old.get(now.id) != now:
                self.attempt_view.load(row.key, refresh=True)
            if (chosen := self.errors.items.current()) is not None and self.error_view.context is not None:
                if self.error_view.context.error.status != chosen.data.status:
                    self.error_view.load(chosen.key, refresh=True)
        task = detail.task
        self.brief.set_parts([
            Part("Название", task.title), Part("Описание", task.description) if task.description.strip() else Part("Описания нет"),
            Part("Критерии приёмки", "\n".join(f"• {c}" for c in task.acceptance_criteria))])

    def _counts(self, errors: str, commits: int, attempts: int) -> None:
        """Errors: open ones out of all in the list."""
        for page, name, count in ((self.errors, "Ошибки", errors), (self.commits, "Коммиты", commits),
                                  (self.attempts, "Попытки", attempts)):
            self.pages.setTabText(self.pages.indexOf(page), f"{name} {count}" if count else name)

    # ---- the head ----

    def _refresh_head(self) -> None:
        task, store = self._task(), self._store
        if task is None or task.id is None:
            return
        running = store.busy_with(task.id)
        project = store.projects.get(task.project_id)
        self.title.setText(f"#{task.id} {t.title(task.title)}", t.full(task.title))
        self.chip.set(*task_chip(task, running))
        limit = project.max_returns if project else "?"
        info = [f"Возвраты {task.returns} из {limit}", t.money(task.cost_usd)]
        if task.crashes:
            info.insert(1, "подряд " + t.plural(task.crashes, "сбой", "сбоя", "сбоев"))
        info += [store.project_name(task.project_id), f"изменена {t.when(task.updated_at)}"]
        self.info.setText(" · ".join(info))
        detail = self.detail
        attempts = detail.attempts if detail is not None else None
        stale = detail is not None and detail.task.updated_at != task.updated_at
        self.steps.set_steps(pipeline(task, project, running, store.current, attempts, stale))
        waiting = task.state == TaskState.HUMAN and attempts is not None and not stale
        unproven = doubts_text(doubts(task, attempts or []), project) if waiting else ""
        self.unproven.show_text(f"{unproven}. Проверьте изменения сами, прежде чем сливать PR." if unproven else "")
        self.reason.show_text(blocked_text(task, attempts if attempts and not stale else []) if task.state == TaskState.BLOCKED else "")
        self.waiting.show_text(waiting_text(task) if waits_for_network(task, running) else "")
        lacks = store.missing_roles(task.project_id, task)
        self.create_agent.setText(f"Создать агента {lacks[0][1].value}" if lacks else "Создать агента")
        self.no_agent.show_text(missing_text(lacks))
        ready = store.online and task.id not in self._acting
        stopped = task.state in (TaskState.HUMAN, TaskState.BLOCKED)
        self.stop.setEnabled(ready and not stopped and not task.paused)
        self.resume.setEnabled(ready and task.paused)
        self.retry.setEnabled(ready and task.state == TaskState.BLOCKED)
        self.pr.setEnabled(self._pr_url() is not None)
        self.bad_link.show_text("" if self._pr_url() or not task.pr_url else (
            "Ссылка на PR не открывается: " + ("она ведёт не в репозиторий проекта. " if project else "проекта нет в списке. ")
            + t.one_line(task.pr_url, 200)))
        self._show_problem()

    def _show_problem(self) -> None:
        self.problem.show_text("\n".join(x for x in (self._failures.get(self.task_id or 0, ""), self._load_problem) if x))

    def _hide_problem(self) -> None:
        self._failures.pop(self.task_id or 0, None)
        self._load_problem = ""
        self._show_problem()

    # ---- actions ----

    def _pr_url(self) -> str | None:
        """The task's link, if it leads to a pull request of its own project."""
        task = self._task()
        project = self._store.projects.get(task.project_id) if task is not None else None
        return t.safe_pr_url(task.pr_url, project.repo) if task is not None and project is not None else None

    def _open_pr(self) -> None:
        if (url := self._pr_url()) is not None:
            self._open_url(url)

    def _stop(self) -> None:
        running = self._store.running
        if running is None or not self._store.busy_with(self.task_id):
            self._act(p.TASK_STOP)
            return
        task_id = self.task_id
        self._ask(self, "Остановить задачу",
                  f"Идёт {t.attempt_name(running.step, running.number)}. Работа этой попытки пропадёт, "
                  "после продолжения шаг начнётся заново.",
                  "Остановить", lambda: self._act(p.TASK_STOP, task_id))

    def _act(self, method: str, task_id: int | None = None) -> None:
        """One action per task at a time. The answer belongs to the task it was asked for, whatever is shown by then."""
        target = task_id if task_id is not None else self.task_id
        if target is None or target in self._acting:
            return
        self._acting.add(target)
        self._failures.pop(target, None)
        self._refresh_head()

        def ok(task: Task) -> None:
            self._acting.discard(target)
            self._store.put_task(task)
            self._refresh_head()

        def failed(failure: Failure) -> None:
            self._acting.discard(target)
            more = " Выполнено ли действие, неизвестно: проверьте состояние задачи." if failure.unknown else ""
            text = f"Не удалось {ACTION[method]} задачу: {failure.text.rstrip('.')}.{more}"
            self._failures[target] = text
            if target != self.task_id or not self.isVisible():
                self.failed_unseen.emit(target, text)
            elif self.task_id is not None:
                self._later()
            self._refresh_head()

        self._store.bridge.request(
            self, method, {"task_id": target}, lambda r: Task.model_validate(r["task"]), ok, failed)


def waiting_text(task: Task) -> str:
    assert task.waiting_until is not None
    return (f"Ждёт сеть: {t.one_line(task.waiting_reason or 'причина не записана', 1000)}\n"
            f"Следующая попытка в {t.when(task.waiting_until)}, служба начнёт её сама.")


def last_error(task: Task, attempts: list[Attempt]) -> str:
    """What the last attempt ran into, unless the reason of the block already says it, if only its beginning."""
    ended = [a for a in attempts if a.status == AttemptStatus.finished]
    last = max(ended, key=lambda a: a.id or 0, default=None)
    error = t.one_line(last.error or "", 1000) if last is not None else ""
    if last is None or not error or error[:60].rstrip("… ") in t.one_line(task.blocked_reason or "", 4000):
        return ""
    return f"Ошибка последней попытки, {t.attempt_name(last.step, last.number)}: {error}\n"


def blocked_text(task: Task, attempts: list[Attempt]) -> str:
    reason = task.blocked_reason or "причина не записана"
    if task.tainted:
        after = "Отзовите секрет: он в истории ветки. Повтор начнёт с чистой ветки от базового коммита."
    else:
        step = task.blocked_step.value if task.blocked_step else "остановленного шага"
        after = f"Повтор обнулит счётчики и продолжит с шага {step}."
    return f"Заблокирована: {t.one_line(reason, 1000)}\n{last_error(task, attempts)}{after}"
