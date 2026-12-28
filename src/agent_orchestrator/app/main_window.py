"""The window: what the agents are doing now, where a human is needed, and the way to everything else."""

from __future__ import annotations

from collections.abc import Callable, Hashable
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import QMainWindow, QMenu, QPushButton, QSplitter, QStackedWidget, QVBoxLayout, QWidget

from agent_orchestrator.models import STEP_ORDER, Agent, Project, Role, Step, Task, TaskState, utcnow

from . import text as t
from .editors import AgentEditor, Editor, NewTask, ProjectEditor
from .history_page import HistoryPage
from .service_page import REQUIRED, ServicePage, tokens_text
from .session import Link
from .steps import doubts_text, waits_for_network
from .store import Store, app_version
from .task_card import Confirm, TaskCard, confirm, task_chip
from .widgets import GAP, Combo, Elided, Notice, Row, RowList, Rule, Stateful, caption, label, panel

NOW_MS = 20_000
TASKS, HISTORY, SERVICE = "tasks", "history", "service"


def task_groups(tasks: list[Task], running_id: int | None, online: bool = True,
                archived: Callable[[Task], bool] = lambda task: False) -> list[tuple[str, list[Task]]]:
    """BLOCKED and HUMAN first, then what is being worked on, then what waits; archived projects ask for nothing."""
    old = [x for x in tasks if archived(x) and x.id != running_id]
    tasks = [x for x in tasks if x not in old]

    def by_state(*states: TaskState) -> list[Task]:
        return [x for x in tasks if x.state in states]

    rest = [x for x in tasks if x.state not in (TaskState.BLOCKED, TaskState.HUMAN)]
    ready = [x for x in rest if not x.paused and x.id != running_id]
    offline = [x for x in ready if waits_for_network(x)]
    ready = [x for x in ready if x not in offline]
    return [(name, group) for name, group in (
        ("Нужен человек", by_state(TaskState.BLOCKED) + by_state(TaskState.HUMAN)[::-1]),
        ("Выполняется" if online else "Выполнялась последней", [x for x in rest if x.id == running_id]),
        ("Ждут сеть", offline),
        ("Ждут своей очереди", [x for x in ready if x.state != TaskState.QUEUED]
         + [x for x in ready if x.state == TaskState.QUEUED]),
        ("На паузе", [x for x in rest if x.paused and x.id != running_id]),
        ("Проекты в архиве", old),
    ) if group]


def task_row(task: Task, running: bool, project: str, unproven: str = "") -> Row:
    """`unproven`: which steps a finished task has not passed."""
    chip, tone = task_chip(task, running)
    if task.state == TaskState.BLOCKED:
        sub = t.one_line(task.blocked_reason or "причина не записана")
    elif task.state == TaskState.HUMAN:
        sub = f"{unproven} · проверьте сами" if unproven else "проверьте и слейте PR"
    elif task.waiting_until is not None and waits_for_network(task, running):
        sub = f"повтор в {t.when(task.waiting_until)}"
    elif task.state == TaskState.QUEUED:
        sub = "ещё не начата"
    else:
        step = Step(task.state.value)
        sub = t.STEP_HINT[step] if running else f"остановлена на {step.value}" if task.paused else f"следующий шаг {step.value}"
    if task.returns and task.state != TaskState.HUMAN:
        sub += f" · возвратов {task.returns}"
    return Row(key=task.id, title=f"#{task.id} {t.title(task.title)}", full=f"#{task.id} {t.full(task.title)}", sub=sub, chip=chip, tone=tone, right=project)


class NowBar(QWidget):
    """The answer to the main question, on every screen."""

    def __init__(self, store: Store, show_task: Callable[[int], None], show_waiting: Callable[[], None]) -> None:
        super().__init__()
        self._store = store
        self.now = Elided(bold=True)
        self.waiting = label(bold=True)
        self.open_now = QPushButton("Открыть")
        self.open_waiting = QPushButton("Показать")
        self.open_now.clicked.connect(lambda: show_task(store.running.task_id) if store.running else None)
        self.open_waiting.clicked.connect(show_waiting)
        row = panel((self.now, 1), self.open_now, self.waiting, self.open_waiting, across=True,
                    margins=(12, 6, 12, 6), spacing=GAP)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(row)
        column.addWidget(Rule())
        timer = QTimer(self)
        timer.setInterval(NOW_MS)
        timer.timeout.connect(self.refresh)
        timer.start()
        for signal in (store.running_changed, store.tasks_changed, store.link_changed, store.status_changed,
                       store.projects_changed):
            signal.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        store = self._store
        running = store.running
        if not store.online:
            stopped = store.link.link == Link.stopped
            self.now.setText("Агенты не работают: служба остановлена" if stopped
                             else "Чем заняты агенты, неизвестно: нет связи со службой")
        elif store.status_error and not store.current:
            self.now.setText("Чем заняты агенты, неизвестно: служба не сообщает состояние")
        elif not store.current:
            self.now.setText("Узнаю, чем заняты агенты…")
        elif running is not None:
            task = store.tasks.get(running.task_id)
            title = f" {t.one_line(task.title, 200)}" if task else ""
            self.now.setText(f"● Сейчас: {t.attempt_name(running.step, running.number)}, "
                             f"{t.lasted(utcnow() - running.started_at)} · #{running.task_id}{title}")
        else:
            self.now.setText("Сейчас агенты ничего не выполняют")
        self.open_now.setVisible(running is not None and store.current)
        waiting = len(store.needs_human())
        text = f"! Ждут вас: {waiting}" if waiting else "Вас ничего не ждёт" if store.loaded else ""
        if offline := store.without_network():
            text += f" · ждут сеть: {len(offline)}, повтор в {t.when(min(x.waiting_until for x in offline if x.waiting_until))}"
        self.waiting.setText(text)
        self.open_waiting.setVisible(bool(waiting))


class MainWindow(QMainWindow):
    def __init__(self, store: Store, open_url: Callable[[str], None], ask: Confirm = confirm) -> None:
        super().__init__()
        self.store = store
        self.project_id: int | None = None
        self._drafts: list[Editor] = []
        self._leaving: list[tuple[Editor, Any]] | None = None  # the edits the user was warned about on closing
        self.setWindowTitle("Agent Orchestrator")
        self.resize(1280, 800)
        self.setMinimumSize(900, 560)

        # left column
        self.nav = RowList("Разделы")
        self.nav.set_rows([Row(TASKS, "Задачи"), Row(HISTORY, "История"), Row(SERVICE, "Служба")])
        self.nav.setFixedHeight(self.nav.sizeHintForRow(0) * 3 + 2)
        self.nav.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.nav.picked.connect(lambda row: self.show_page(row.key) if row else None)
        self.projects, self.agents = RowList("Проекты"), RowList("Агенты")
        self.projects.picked.connect(self._pick_project)
        self.projects.opened.connect(lambda row: self.edit_project(row.key) if row.key else None)
        self.agents.opened.connect(lambda row: self._open_agent(row.key))
        self.agents.clicked.connect(lambda index: self._open_agent(self.agents.rows()[index.row()].key))
        self.projects_state, self.agents_state = Stateful(self.projects), Stateful(self.agents)
        self.edit = QPushButton("Настроить")
        self.edit.clicked.connect(lambda: self._with_project(self.edit, self.edit_project))
        self.add_project = QPushButton("+ Проект")
        self.add_project.clicked.connect(lambda: self.edit_project(None))
        self.add_agent = QPushButton("+ Агент")
        self.add_agent.clicked.connect(lambda: self._with_project(self.add_agent, self.new_agent))
        side = panel(
            self.nav, Rule(), self._heading("Проекты"), (self.projects_state, 3),
            panel(self.add_project, self.edit, across=True, margins=(8, 4, 8, 8), spacing=6), Rule(),
            self._heading("Агенты"), (self.agents_state, 3),
            panel(self.add_agent, across=True, margins=(8, 4, 8, 8)))
        side.setMinimumWidth(190)

        # task list
        self.state_filter = Combo()
        self.state_filter.setAccessibleName("Состояние")
        self.state_filter.addItem("Все состояния", None)
        for state in (TaskState.BLOCKED, TaskState.HUMAN, TaskState.QUEUED, *(TaskState(s.value) for s in STEP_ORDER)):
            self.state_filter.addItem((t.STATE[state][:1].upper() + t.STATE[state][1:]) if state in t.STATE else state.value, state)
        self.state_filter.currentIndexChanged.connect(self.refresh_tasks)
        self.add_task = QPushButton("+ Задача")
        self.add_task.clicked.connect(self.new_task)
        self.tasks = RowList("Задачи")
        self.tasks.picked.connect(self._pick_task)
        self.tasks_state = Stateful(self.tasks)
        middle = panel(panel((self.state_filter, 1), self.add_task, across=True, margins=(10, 8, 10, 8), spacing=GAP),
                       (self.tasks_state, 1))
        middle.setMinimumWidth(250)

        # right side
        self.card = TaskCard(store, open_url, ask)
        self.card.new_agent.connect(self.new_agent)
        self.card.failed_unseen.connect(self._failed_unseen)
        self.right = QStackedWidget()
        self.right.addWidget(self.card)
        self.right.setMinimumWidth(400)
        work = QSplitter()
        work.setChildrenCollapsible(False)
        work.addWidget(middle)
        work.addWidget(self.right)
        work.setStretchFactor(0, 2)
        work.setStretchFactor(1, 5)
        work.setSizes([310, 760])
        self.history = HistoryPage(store)
        self.history.open_task.connect(self.show_task)
        self.service = ServicePage(store, ask)
        self.pages = QStackedWidget()
        for page in (work, self.history, self.service):
            self.pages.addWidget(page)

        # strips above everything
        self.now = NowBar(store, self.show_task, self.show_waiting)
        self.link = Notice("warn", "!")
        self.link_action = self.link.add_button("", self._link_action)
        self.link_log = self.link.add_button("Журнал", lambda: self.show_page(SERVICE))
        self.tokens = Notice("danger", "✕")
        self.restart_tokens = self.tokens.add_button("Перезапустить", self._restart_for_tokens)
        self.version = Notice("info", "i")
        self.version_restart = self.version.add_button("Перезапустить службу", self.service.ask_restart)
        self.version.add_button("Позже", lambda: self._hide_version())
        self._version_hidden = ""
        self.drafts = Notice("info", "✎")
        self.drafts.add_button("Вернуться", self._back_to_draft)

        self.trouble = Notice("danger", "✕")  # an action that failed after the user went elsewhere
        self._trouble_task: int | None = None
        self.trouble.add_button("Открыть задачу", self._open_trouble)
        self.trouble.add_button("Скрыть", lambda: self.trouble.show_text(""))
        self.stale = Notice("warn", "!")
        self.stale.add_button("Повторить", store.reload)

        body = QSplitter()
        body.setChildrenCollapsible(False)
        body.addWidget(side)
        body.addWidget(self.pages)
        body.setStretchFactor(1, 1)
        body.setSizes([205, 1075])
        self.setCentralWidget(panel(
            self.now, self.link, self.tokens, self.stale, self.trouble, self.version, self.drafts, (body, 1)))

        for keys, action in (
            ("Ctrl+1", lambda: self.show_page(TASKS)), ("Ctrl+2", lambda: self.show_page(HISTORY)),
            ("Ctrl+3", lambda: self.show_page(SERVICE)), ("Ctrl+N", self.new_task), ("F5", self._reload),
        ):
            QShortcut(QKeySequence(keys), self, activated=action)
        self.add_task.setToolTip("Ctrl+N")

        store.link_changed.connect(self._refresh_link)
        store.status_changed.connect(self._refresh_tokens)
        store.projects_changed.connect(self._refresh_projects)
        store.agents_changed.connect(lambda _: self._refresh_agents())
        store.tasks_changed.connect(self.refresh_tasks)
        store.running_changed.connect(self.refresh_tasks)
        store.loaded_changed.connect(self.refresh_tasks)
        self._opened_first = False
        store.status_changed.connect(self._open_first)
        store.running_changed.connect(self._open_first)
        self.nav.pick(TASKS)
        self._refresh_projects()
        self._refresh_link()
        self.refresh_tasks()

    @staticmethod
    def _heading(text: str) -> QWidget:
        return panel(label(text, bold=True), margins=(10, 8, 10, 4))

    # ---- moving around ----

    def show_page(self, key: str) -> None:
        self.nav.pick(key, silent=True)
        self.pages.setCurrentIndex((TASKS, HISTORY, SERVICE).index(key))
        self._refresh_drafts()

    def show_task(self, task_id: int) -> None:
        self.show_page(TASKS)
        if not self.tasks.pick(task_id):  # hidden by a filter
            self.state_filter.setCurrentIndex(0)
            self.projects.pick(0)
            self.tasks.pick(task_id)
        self._pick_task(self.tasks.current())

    def show_waiting(self) -> None:
        waiting = task_groups(self.store.needs_human(), None)
        if waiting:
            self.show_task(waiting[0][1][0].id)  # type: ignore[arg-type]

    def _open_first(self) -> None:
        """Right after the start show what is running, once; after that only the user chooses."""
        store = self.store
        if self._opened_first or not store.loaded or store.status is None:
            return
        if store.status.running_task_id is not None and store.running is None:
            return  # its attempt is still being read
        self._opened_first = True
        if store.running is not None and self.card.task_id is None and not self._drafts and self.pages.currentIndex() == 0:
            self.tasks.pick(store.running.task_id)

    def _failed_unseen(self, task_id: int, text: str) -> None:
        self._trouble_task = task_id
        self.trouble.show_text(f"#{task_id}: {text}")

    def _open_trouble(self) -> None:
        self.trouble.show_text("")
        if self._trouble_task is not None:
            self.show_task(self._trouble_task)

    def _reload(self) -> None:
        if self.store.online:
            self.store.reload()
            if self.pages.currentWidget() is self.history:
                self.history.reload()

    # ---- projects and agents ----

    def _refresh_projects(self) -> None:
        rows = [Row(0, "Все проекты")] + [
            Row(x.id, x.name, sub="" if x.protected_paths else "нет защищённых путей")
            for x in self.store.projects.values()]
        self.projects.set_rows(rows)
        if self.project_id is not None and self.project_id not in self.store.projects:
            self.project_id = None
        if self.projects.current() is None:
            self.projects.pick(self.project_id or 0, silent=True)
        self._refresh_agents()
        self.refresh_tasks()
        self._refresh_actions()

    def _pick_project(self, row: Row | None) -> None:
        self.project_id = (row.key or None) if row else None
        form = self.right.currentWidget()
        if isinstance(form, NewTask) and not form.dirty():
            form.choose_project(self.project_id)
        self._refresh_agents()
        self.refresh_tasks()
        self._refresh_actions()

    def _refresh_agents(self) -> None:
        store = self.store
        shown = [self.project_id] if self.project_id else list(store.projects)
        rows = []
        failed = {i: store.agents_error[i] for i in shown if i in store.agents_error}
        for project_id in shown:
            for a in store.agents.get(project_id, []):
                where = "" if self.project_id else store.project_name(project_id)
                rows.append(Row(a.id, t.title(a.name, 80), chip="" if a.active else "выключен",
                                sub=" · ".join(x for x in (t.ROLE[a.role], where) if x), data=a))
        self.agents.set_rows(rows)
        editor = self.right.currentWidget()
        if isinstance(editor, Editor) and editor.place[1] is not None:
            self.agents.pick(editor.place[1], silent=True)
        if failed:  # an old list would pass for the present one
            self.agents_state.failed("; ".join(f"{store.project_name(i)}: {text}" for i, text in failed.items()),
                                     lambda: [store.reload_agents(i) for i in failed])
        elif rows:
            self.agents_state.show_view()
        elif any(i not in store.agents for i in shown):
            self.agents_state.loading()
        else:
            self.agents_state.show_message("Агентов нет" if shown else "")

    def _refresh_actions(self) -> None:
        online = self.store.online
        some = bool(self.store.projects)
        self.edit.setEnabled(some)
        for button in (self.edit, self.add_agent):
            button.setText(button.text().removesuffix("…") + ("" if self.project_id or not some else "…"))
            button.setToolTip("" if self.project_id else "Спросит, какой проект" if some else "Сначала добавьте проект")
        self.add_project.setEnabled(online)
        self.add_agent.setEnabled(online and some)
        self.add_task.setEnabled(online and some)

    def _with_project(self, button: QPushButton, action: Callable[[int], None]) -> None:
        """Run `action` for the chosen project; with all projects shown, ask which one."""
        if self.project_id is not None:
            action(self.project_id)
            return
        menu = QMenu(button)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        for project in self.store.projects.values():
            menu.addAction(caption(project.name)).triggered.connect(lambda _=False, i=project.id: action(i))
        menu.popup(button.mapToGlobal(button.rect().topLeft()))

    # ---- tasks ----

    def refresh_tasks(self) -> None:
        store = self.store
        state = self.state_filter.currentData()
        tasks = [x for x in store.tasks.values()
                 if self.project_id in (None, x.project_id) and state in (None, x.state)]
        running_id = store.running.task_id if store.running else None
        rows: list[Row] = []
        for name, group in task_groups(tasks, running_id, store.current, store.is_archived):
            rows.append(Row(("group", name), f"{name} · {len(group)}", header=True))
            rows += [task_row(x, store.busy_with(x.id), "" if self.project_id else store.project_name(x.project_id),
                              doubts_text(store.doubts(x), store.projects.get(x.project_id))) for x in group]
        self.tasks.set_rows(rows)
        self.stale.show_text(f"Списки не обновились: {store.load_error}"
                             if store.load_error and store.loaded and store.online else "")
        if rows:
            self.tasks_state.show_view()
        elif not store.loaded:
            if store.online and not store.load_error:
                self.tasks_state.loading()
            elif store.online:
                self.tasks_state.failed(store.load_error, store.reload)
            else:
                self.tasks_state.show_message("Нет связи со службой", "Задачи появятся после подключения.")
        elif not store.projects:
            self.tasks_state.show_message("Проектов ещё нет", "Добавьте проект, затем поставьте первую задачу.",
                                          "Добавить проект", lambda: self.edit_project(None))
        elif state is not None:
            self.tasks_state.show_message("Таких задач нет", "", "Показать все",
                                          lambda: self.state_filter.setCurrentIndex(0))
        else:
            self.tasks_state.show_message("Задач ещё нет", "Опишите задачу и критерии, остальное сделают агенты.",
                                          "Поставить задачу", self.new_task)
        self._refresh_actions()

    def _pick_task(self, row: Row | None) -> None:
        if row is None:
            return
        self.card.show_task(row.key)
        self._show_right(self.card)

    # ---- editors ----

    def new_task(self) -> None:
        if self.store.projects:
            self._edit(("task",), lambda: NewTask(self.store, self.project_id))
            form = self.right.currentWidget()
            if isinstance(form, NewTask) and not form.dirty():
                form.choose_project(self.project_id)

    def edit_project(self, project_id: int | None) -> None:
        project: Project | None = self.store.projects.get(project_id) if project_id else None
        self._edit(("project", project_id), lambda: ProjectEditor(self.store, project), project_id)

    def new_agent(self, project_id: int | None, role: Role | None = None) -> None:
        if project_id is not None:
            self._edit(("new agent", project_id, role), lambda: AgentEditor(self.store, project_id, None, role),
                       project_id)

    def _open_agent(self, agent_id: int) -> None:
        agent: Agent | None = next(
            (a for agents in self.store.agents.values() for a in agents if a.id == agent_id), None)
        if agent is not None:
            self._edit(("agent", agent_id),
                       lambda: AgentEditor(self.store, agent.project_id, agent), agent.project_id, agent_id)

    def _edit(self, key: Hashable, make: Callable[[], Editor], project_id: int | None = None,
              agent_id: int | None = None) -> None:
        """`project_id` and `agent_id` are what the sidebar marks while the form is open."""
        editor = next((e for e in self._drafts if e.key == key), None)
        if editor is None:
            editor = make()
            editor.key, editor.place = key, (project_id, agent_id)
            self._drafts.append(editor)
            self.right.addWidget(editor)
            editor.changed.connect(self._refresh_drafts)
            editor.touched.connect(self._typed)
            editor.closed.connect(self._drop)
            editor.saved.connect(self._saved)
        self.show_page(TASKS)
        self._show_right(editor)
        editor.setFocus()
        first = editor.nextInFocusChain()
        if first is not None:
            first.setFocus(Qt.FocusReason.OtherFocusReason)

    def _show_right(self, widget: QWidget) -> None:
        """Shows a card or a form; untouched forms left behind are closed, edited ones stay as drafts."""
        self.right.setCurrentWidget(widget)
        if widget is not self.card:
            self.tasks.unpick()
        self._mark_open(widget)
        for editor in list(self._drafts):
            if editor is not widget and not editor.dirty() and not editor._busy:
                self._drop(editor)
        self._refresh_drafts()

    def _mark_open(self, widget: QWidget) -> None:
        """The sidebar shows whose form is open."""
        project_id, agent_id = widget.place if isinstance(widget, Editor) else (None, None)
        if project_id is not None and project_id != self.project_id:
            self.projects.pick(project_id)
        if agent_id is None or not self.agents.pick(agent_id, silent=True):
            self.agents.unpick()

    def _drop(self, editor: Editor) -> None:
        if editor not in self._drafts:
            return
        self._drafts.remove(editor)
        if self.right.currentWidget() is editor:
            self.right.setCurrentWidget(self.card)
            self.agents.unpick()
            if self.card.task_id is not None:
                self.tasks.pick(self.card.task_id, silent=True)
        self.right.removeWidget(editor)
        editor.deleteLater()
        self._refresh_drafts()

    def _saved(self, editor: Editor, result: Any) -> None:
        if isinstance(result, Task):
            self.store.put_task(result)
            if editor in self._drafts and not editor.dirty():
                here = self.right.currentWidget() is editor and self.pages.currentIndex() == 0
                self._drop(editor)
                if here:
                    self.show_task(result.id)  # type: ignore[arg-type]
        elif isinstance(result, Project):  # a new one has an id from now on
            editor.key, editor.place = ("project", result.id), (result.id, None)
            self.store.reload_projects()
        elif isinstance(result, Agent):
            editor.key, editor.place = ("agent", result.id), (result.project_id, result.id)
            self.store.reload_agents(result.project_id)
        self._refresh_drafts()

    def _hidden_drafts(self) -> list[Editor]:
        on_tasks = self.pages.currentIndex() == 0
        return [e for e in self._drafts
                if e.dirty() and not (on_tasks and self.right.currentWidget() is e)]

    def _refresh_drafts(self) -> None:
        if not any(e.dirty() for e in self._drafts):
            self._leaving = None
        hidden = self._hidden_drafts()
        if self._leaving is not None:
            self.drafts.show_text("Есть несохранённые правки: " + ", ".join(
                e.name for e in self._drafts if e.dirty()) + ". Закройте окно ещё раз, чтобы отбросить их.", "warn", "!")
        else:
            self.drafts.show_text(
                "Несохранённые правки: " + ", ".join(e.name for e in hidden) if hidden else "", "info", "✎")

    def _typed(self) -> None:
        """The warning given on closing was about older edits: it has to be given again."""
        if self._leaving is not None:
            self._leaving = None
            self._refresh_drafts()

    def _back_to_draft(self) -> None:
        self._leaving = None
        editor = next(iter(self._hidden_drafts()), None)
        if editor is not None:
            self.show_page(TASKS)
            self._show_right(editor)
        self._refresh_drafts()

    # ---- connection ----

    def _refresh_link(self) -> None:
        store, link = self.store, self.store.link
        auto = store.bridge.autostart
        action = {Link.failed: "Запустить снова", Link.stopped: "Запустить", Link.mismatch: "Перезапустить службу",
                  Link.offline: "Подключиться сейчас"}.get(link.link, "")
        if not auto and link.link in (Link.stopped, Link.mismatch):
            action = "Подключиться сейчас"  # there is no service here to start
        self.link_action.setText(action)
        self.link_action.setVisible(bool(action))
        self.link_log.setVisible(bool(link.log_tail))
        text = "" if store.online else link.text or "Подключаюсь к службе…"
        if text and store.loaded:
            text += " Данные ниже только для чтения."
        self.link.show_text(text, "danger" if link.link == Link.failed else "warn" if link.link != Link.connecting else "info")
        self._refresh_tokens()
        differs = store.version_differs and link.service_version != self._version_hidden
        self.version_restart.setVisible(auto)
        self.version.show_text(
            f"Служба версии {t.one_line(link.service_version or '', 40)}, приложение {app_version()}. "
            "Перезапустите службу, чтобы версии совпали." if differs else "")
        self._refresh_actions()
        self.refresh_tasks()

    def _refresh_tokens(self) -> None:
        status = self.store.status if self.store.online else None
        missing = [x for x in REQUIRED if x in status.missing_tokens] if status is not None else []
        self.restart_tokens.setVisible(self.store.bridge.autostart)
        self.tokens.show_text(tokens_text(missing, status.env_path) if status is not None and missing else "")

    def _restart_for_tokens(self) -> None:
        self.show_page(SERVICE)  # where a refusal is shown
        self.service.ask_restart()

    def _hide_version(self) -> None:
        self._version_hidden = self.store.link.service_version or ""
        self._refresh_link()

    def _link_action(self) -> None:
        if self.store.link.link == Link.mismatch and self.store.bridge.autostart:
            self.service.ask_restart()
        else:
            self.store.bridge.start_service()

    # ---- the end ----

    def closeEvent(self, event: QCloseEvent) -> None:
        """Closing leaves the service running. Unsaved edits ask for a second close instead of a dialog."""
        edits = [(e, e.value()) for e in self._drafts if e.dirty()]
        if edits and edits != self._leaving:
            self._leaving = edits
            self._refresh_drafts()
            event.ignore()
            return
        event.accept()
