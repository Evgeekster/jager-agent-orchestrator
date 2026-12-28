"""The service itself: is it well, which tokens are missing, start, restart and stop."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFormLayout, QPushButton, QVBoxLayout, QWidget

from agent_orchestrator.api import protocol as p
from agent_orchestrator.models import utcnow

from . import text as t
from .bridge import Failure
from .session import Link
from .store import Store, app_version
from .task_card import Confirm, confirm
from .widgets import Chip, GAP, Notice, TextView, label, panel

TOKENS = {
    "CLAUDE_CODE_OAUTH_TOKEN": "без него агенты не запустятся; создайте его командой claude setup-token",
    "AO_GITHUB_TOKEN": "без него служба не отправит ветку и не откроет PR",
    "AO_TELEGRAM_TOKEN": "без него не придут уведомления в Telegram",
}
LINK = {
    Link.connecting: ("подключаюсь", "neutral"), Link.online: ("работает", "ok"), Link.offline: ("нет связи", "warn"),
    Link.failed: ("не запускается", "danger"), Link.mismatch: ("другая версия", "warn"),
    Link.stopped: ("остановлена", "neutral"),
}


REQUIRED = ("CLAUDE_CODE_OAUTH_TOKEN", "AO_GITHUB_TOKEN")  # no task can be finished without them


def tokens_text(missing: list[str], env_path: str) -> str:
    rows = [f"{name}: {TOKENS.get(name, 'не задан')}" for name in missing]
    return ("Не хватает токенов:\n" + "\n".join(rows)
            + f"\nДобавьте строку ИМЯ=значение в файл {t.one_line(env_path, 400)} и перезапустите службу. "
              "Значения вводятся только там.")


class ServicePage(QWidget):
    def __init__(self, store: Store, ask: Confirm = confirm) -> None:
        super().__init__()
        self._store = store
        self._ask = ask
        self._busy = False
        self.chip = Chip()
        self.link_text = label(wrap=True, quiet=True)
        self.detail = label(wrap=True, quiet=True, selectable=True)
        self.values = {k: label("—", selectable=True, wrap=True) for k in (
            "Сейчас выполняет", "Запущена", "Версия службы", "Версия приложения", "Протокол", "PID", "Сокет")}
        form = QFormLayout()
        form.setHorizontalSpacing(20)
        form.setVerticalSpacing(6)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        for name, value in self.values.items():
            form.addRow(label(name, quiet=True), value)
        facts = QWidget()
        facts.setLayout(form)
        self.problems = Notice("danger", "✕")
        self.tokens = Notice("warn", "!")
        self.message = Notice("warn", "!")  # about the last command
        self.unread = Notice("warn", "!")
        self.start = QPushButton("Запустить")
        self.restart = QPushButton("Перезапустить")
        self.stop = QPushButton("Остановить службу")
        self.start.clicked.connect(store.bridge.start_service)
        self.restart.clicked.connect(lambda: self.ask_restart())
        self.stop.clicked.connect(lambda: self._halt(restart=False, force=False))
        buttons = panel(self.start, self.restart, self.stop, across=True, spacing=6)
        buttons.layout().addStretch(1)  # type: ignore[union-attr]
        self.tail_title = label("Конец журнала службы", bold=True)
        self.tail = TextView("Конец журнала службы", log=True)
        self.tail.setFrameShape(TextView.Shape.StyledPanel)
        column = QVBoxLayout(self)
        column.setContentsMargins(16, 12, 16, 12)
        column.setSpacing(10)
        head = panel(label("Служба", bold=True, larger=2), self.chip, across=True, spacing=GAP)
        head.layout().addStretch(1)  # type: ignore[union-attr]
        for w in (head, self.link_text, self.detail, self.message, self.unread, self.problems, self.tokens, facts, buttons, label(
                "Закрытие окна не останавливает службу: агенты продолжают работать.", quiet=True, wrap=True),
                self.tail_title):
            column.addWidget(w)
        column.addWidget(self.tail, 3)
        column.addStretch(1)
        store.link_changed.connect(self.refresh)
        store.status_changed.connect(self.refresh)
        store.running_changed.connect(self.refresh)
        self._tail_text = ""
        self.refresh()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if self._store.online:
            self._store.reload_status()

    def refresh(self) -> None:
        store, link = self._store, self._store.link
        self.chip.set(*LINK[link.link])
        self.link_text.setText(t.clean(link.text))
        self.link_text.setVisible(bool(link.text))
        self.detail.setText(f"Системная ошибка: {t.one_line(link.detail)}")
        self.detail.setVisible(bool(link.detail))
        status = store.status
        shown = {"Версия приложения": app_version() or "неизвестна", "Сокет": str(store.bridge.socket),
                 "Версия службы": link.service_version or "—"}
        if status is not None and store.online:
            running = store.running
            now = "ничего, ждёт задачу"
            if not store.current:
                now = "неизвестно"
            elif running is not None:
                task = store.tasks.get(running.task_id)
                now = f"{t.attempt_name(running.step, running.number)}, задача #{running.task_id} " \
                      f"{t.one_line(task.title, 120) if task else ''}"
            shown |= {"Сейчас выполняет": now, "PID": str(status.pid), "Протокол": str(status.protocol),
                      "Запущена": f"{t.when(status.started_at)}, {t.lasted(utcnow() - status.started_at)} назад"}
        for name, value in self.values.items():
            value.setText(shown.get(name, "—"))
        known = status if store.online else None
        self.problems.show_text("\n".join(t.one_line(x, 500) for x in known.problems) if known else "")
        self.tokens.show_text(tokens_text(known.missing_tokens, known.env_path)
                              if known and known.missing_tokens else "")
        self.unread.show_text(f"Состояние службы не загрузилось: {store.status_error}"
                              if store.online and store.status_error else "")
        auto = store.bridge.autostart
        self.start.setText("Запустить" if auto and link.link in (Link.stopped, Link.failed) else "Подключиться сейчас")
        self.start.setVisible(link.link in (Link.stopped, Link.failed, Link.offline) or (
            link.link == Link.mismatch and not auto))
        self.restart.setVisible(store.bridge.autostart)
        self.restart.setEnabled(link.link in (Link.online, Link.mismatch) and not self._busy)
        self.stop.setEnabled(link.link in (Link.online, Link.mismatch) and not self._busy)
        if link.log_tail != self._tail_text:
            self._tail_text = link.log_tail
            self.tail.set_text(link.log_tail)
        self.tail.setVisible(bool(link.log_tail))
        self.tail_title.setVisible(bool(link.log_tail))

    # ---- stopping ----

    def ask_restart(self) -> None:
        self._halt(restart=True, force=False)

    def _halt(self, restart: bool, force: bool) -> None:
        if self._busy:
            return
        self._busy = True
        self.message.show_text("")
        self.refresh()

        def done(_: Any = None) -> None:
            self._busy = False
            self.refresh()

        def failed(failure: Failure) -> None:
            done()
            if failure.code == p.INVALID_STATE and not force and (restart is False or self._store.bridge.autostart):
                action = "Перезапустить" if restart else "Остановить"
                self._ask(self.window(), f"{action} службу",
                          "Агент сейчас выполняет шаг. Работа этой попытки пропадёт, шаг начнётся заново "
                          "после запуска службы.", action, lambda: self._halt(restart, force=True))
            else:
                self.message.show_text(failure.text)

        self._store.bridge.run(
            self, lambda s: s.restart(force) if restart else s.stop(force), done, failed)


