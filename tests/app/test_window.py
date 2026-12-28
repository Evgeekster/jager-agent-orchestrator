"""Main window and task card against FakeService through the real socket."""
import re
import time
from pathlib import Path

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QMessageBox

import agent_orchestrator.app as app_package
from agent_orchestrator.app.session import Link
from agent_orchestrator.app.steps import pipeline
from agent_orchestrator.app.task_card import confirm, log_rows
from agent_orchestrator.app.widgets import RowList, TextView, Row, tip
from agent_orchestrator.api import protocol as p
from agent_orchestrator.launcher import LaunchError
from agent_orchestrator.models import AttemptStatus, LogLine, LogStream, Outcome, Step, Task, TaskState, utcnow

from .conftest import slow

EVIL = '<b>жирно</b><img src="file:///etc/passwd">&amp;'


def titles(rows):
    return [r.title for r in rows.rows() if r.header]


def keys(rows):
    return [r.key for r in rows.rows() if not r.header]


# ---- what is going on and where a human is needed ----

def test_blocked_and_human_come_first_then_the_running_task(ui):
    w = ui.window
    assert [x.split(" · ")[0] for x in titles(w.tasks)] == [
        "Нужен человек", "Выполняется", "Ждут своей очереди", "На паузе"]
    assert keys(w.tasks)[:4] == [3, 4, 6, 1]
    assert "DEV №3" in w.now.now.text() and "#1 Удаление VM" in w.now.now.text()
    assert w.now.waiting.text() == "! Ждут вас: 3"
    assert w.card.task_id == 1  # the running task is opened by itself once


def test_project_and_state_filters(ui):
    w = ui.window
    w.projects.pick(2)
    assert keys(w.tasks) == [12, 13] and [r.data.project_id for r in w.agents.rows()] == [2, 2]
    w.projects.pick(0)
    w.state_filter.setCurrentIndex(w.state_filter.findData(TaskState.BLOCKED))
    assert keys(w.tasks) == [3, 4]
    w.show_task(1)  # reached from elsewhere: the filter gives way
    assert w.tasks.current().key == 1


def test_live_change_moves_the_task_and_keeps_the_choice(ui):
    w = ui.window
    ui.card(3)
    ui.host.run(ui.host.fake.retry_task(3))
    ui.wait(lambda: keys(w.tasks)[:2] == [4, 6])
    assert w.tasks.current().key == 3 and not w.card.retry.isEnabled()
    assert not w.card.reason.text()


def test_keyboard_walks_the_list_past_group_headers(ui):
    w = ui.window
    w.tasks.setFocus()
    w.tasks.pick(6)
    QTest.keyClick(w.tasks, Qt.Key.Key_Down)
    assert w.card.task_id == 1
    QTest.keyClick(w, Qt.Key.Key_2, Qt.KeyboardModifier.ControlModifier)
    assert w.pages.currentWidget() is w.history


# ---- the card ----

@pytest.mark.parametrize("task_id,enabled", [
    (1, {"stop"}), (2, {"resume"}), (3, {"retry"}), (6, {"pr"}), (7, {"stop"}),
])
def test_buttons_follow_the_state(ui, task_id, enabled):
    card = ui.card(task_id)
    assert {n for n in ("stop", "resume", "retry", "pr") if getattr(card, n).isEnabled()} == enabled


def test_pipeline_states(ui):
    store = ui.store
    tries = lambda task_id: [a for a in ui.host.fake.attempts.values() if a.task_id == task_id]  # noqa: E731
    signs = lambda task_id, running=False, online=True: [  # noqa: E731
        s[1] for s in pipeline(store.tasks[task_id], store.projects[1], running, online, tries(task_id))]
    assert signs(3) == ["✓", "✓", "✕", "", ""]
    assert signs(1, running=True) == ["●", "", "", "", ""]
    assert signs(1, online=False)[0] == "?"
    assert signs(2)[0] == "‖"
    assert signs(6) == ["✓"] * 5


def test_stopping_a_running_step_asks_first(ui):
    card = ui.card(1)
    card.stop.click()
    (title, text, action, accept), = ui.asked
    assert "DEV №3" in text and not ui.host.fake.tasks[1].paused
    accept()
    ui.wait(lambda: card.resume.isEnabled())
    assert ui.host.fake.tasks[1].paused and "ничего не выполняют" in ui.window.now.now.text()
    card.resume.click()
    ui.wait(lambda: card.stop.isEnabled())
    assert len(ui.asked) == 1


def test_stopping_a_waiting_task_does_not_ask(ui):
    card = ui.card(7)
    card.stop.click()
    ui.wait(lambda: ui.host.fake.tasks[7].paused)
    assert ui.asked == []


def test_block_reason_and_what_a_retry_does(ui):
    assert "сбой шага REVIEW 3 раза подряд" in ui.card(3).reason.text()
    assert "с шага REVIEW" in ui.window.card.reason.text()
    assert "чистой ветки" in ui.card(4).reason.text() and "Отзовите" in ui.window.card.reason.text()


def test_tab_counts_match_the_lists(ui):
    card = ui.card(1)
    names = [card.pages.tabText(i) for i in range(card.pages.count())]
    assert names == ["Лог", "Ошибки 3 из 4", "Коммиты 2", "Попытки 8", "Задание"]
    assert len(card.errors.items.rows()) == 4


def test_failed_action_is_shown_in_place(ui):
    card = ui.card(3)
    ui.host.do(ui.host.fake.tasks.__setitem__, 3, ui.host.fake.tasks[3].model_copy(update={"state": TaskState.DEV}))
    card.retry.click()
    ui.wait(lambda: card.problem.text())
    assert "BLOCKED" in card.problem.text()


def test_pr_opens_only_on_github(ui):
    ui.card(6).pr.click()
    assert ui.opened == ["https://github.com/owner/cloud-emulator/pull/7"]
    ui.host.do(ui.host.fake._changed, ui.host.fake.tasks[6], pr_url="https://github.com@evil.io/1")
    ui.wait(lambda: not ui.window.card.pr.isEnabled())
    ui.window.card._open_pr()
    assert len(ui.opened) == 1 and "не открывается" in ui.window.card.bad_link.text()
    ui.host.do(ui.host.fake._changed, ui.host.fake.tasks[6], pr_url="https://github.com/evil/other/pull/9")
    ui.wait(lambda: "evil" in ui.window.card.bad_link.text())
    ui.window.card._open_pr()
    assert len(ui.opened) == 1 and not ui.window.card.pr.isEnabled()
    ui.host.do(ui.host.fake._changed, ui.host.fake.tasks[6], pr_url="https://github.com/owner/cloud-emulator/pull/8")
    ui.wait(lambda: ui.window.card.pr.isEnabled() and not ui.window.card.bad_link.text())


def test_missing_security_agent_is_offered_with_a_prompt(ui):
    card = ui.card(12)
    ui.host.do(ui.host.fake.projects.__setitem__, 2, ui.host.fake.projects[2].model_copy(update={
        "enabled_steps": ui.host.fake.projects[1].enabled_steps}))
    ui.store.reload_projects()
    ui.wait(lambda: "нет агента security: на шаге SECURITY" in card.no_agent.text())
    card.create_agent.click()
    editor = ui.window.right.currentWidget()
    assert editor.value()["role"] == "security" and editor.value()["prompt"] and editor.save.isEnabled()
    editor.save.click()
    ui.wait(lambda: not card.no_agent.text())
    assert any(a.role == "security" and a.project_id == 2 for a in ui.host.fake.agents.values())
    assert not ui.card(1).no_agent.text()


# ---- the live log ----

def log(ui):
    return ui.window.card.log.log.view


def test_log_follows_only_at_the_end(ui):
    ui.card(1)
    view, bar = log(ui), log(ui).verticalScrollBar()
    ui.host.run(ui.host.fake.emit_log(200))
    ui.wait(lambda: "живая строка 202" in view.toPlainText())
    assert view.at_end()
    bar.setValue(20)
    ui.host.run(ui.host.fake.emit_log(100))
    ui.wait(lambda: "живая строка 302" in view.toPlainText())
    jump = ui.window.card.log.log.jump
    assert bar.value() == 20 and jump.isVisible() and "100" in jump.text()
    jump.click()
    assert view.at_end() and not jump.isVisible()


def test_log_survives_a_service_restart_without_gaps_or_repeats(ui):
    ui.card(1)
    for _ in range(2):
        ui.host.run(ui.host.fake.emit_log(30))
        ui.host.down()
        ui.host.run(ui.host.fake.emit_log(30))
        ui.wait(lambda: ui.store.online and ui.host.server is not None)
    ui.wait(lambda: "живая строка 122" in log(ui).toPlainText())
    ui.pump(0.2)
    numbers = [int(x) for x in re.findall(r"живая строка (\d+)", log(ui).toPlainText())]
    assert numbers == list(range(3, 123))


def test_log_switches_to_a_new_attempt_unless_another_was_chosen(ui):
    card = ui.card(3)
    first = card.log.attempt_id
    new = ui.host.do(ui.host.fake.add_crash, 3, "ещё сбой")
    ui.wait(lambda: card.log.attempt_id == new)
    card.log.choice.setCurrentIndex(card.log.choice.findData(first))
    card.log._follow_choice()
    ui.host.do(ui.host.fake.add_crash, 3, "и ещё")
    ui.wait(lambda: len(card.attempts.items.rows()) == 7)
    assert card.log.attempt_id == first


class Heartbeat:
    """The longest time the UI thread did not get to its timer."""

    def __init__(self):
        self.worst, self._last = 0.0, time.perf_counter()
        self.timer = QTimer()
        self.timer.timeout.connect(self.beat)
        self.timer.start(5)

    def beat(self):
        now = time.perf_counter()
        self.worst, self._last = max(self.worst, now - self._last), now


def test_window_stays_responsive_with_a_long_log(ui):
    fake = ui.host.fake
    for i in range(50_000):
        fake._log(fake.running_attempt().id, f"строка {i} " + "x" * 80)
    ui.card(3)
    beat = Heartbeat()
    ui.card(1)
    ui.wait(lambda: log(ui).blockCount() >= 50_000 and not log(ui).busy(), 60)
    assert beat.worst < 0.4, beat.worst


def test_window_stays_responsive_with_a_2_mb_diff(ui):
    card = ui.card(6)
    beat = Heartbeat()
    card.pages.setCurrentWidget(card.commits)
    diff = card.commit_view.diff
    ui.wait(lambda: card.commit_view.commit is not None and not diff.busy() and diff.blockCount() > 10_000, 60)
    assert beat.worst < 0.4, beat.worst
    assert "обрезан" in card.commit_view.cut.text()
    assert "<b>" in diff.toPlainText() and "\x1b" not in diff.toPlainText()


def test_one_enormous_line_does_not_freeze(qapp, ui):
    view = TextView("x", wrap=True)
    view.resize(500, 300)
    view.show()
    beat = Heartbeat()
    view.set_text("я" * 2_000_000)
    ui.wait(lambda: not view.busy(), 60)
    ui.pump(0.1)
    assert beat.worst < 0.4, beat.worst
    assert view.toPlainText().replace("\n↳ ", "") == "я" * 2_000_000


# ---- connection ----

def test_offline_keeps_data_read_only_and_recovers(host, paths, make_ui):
    host.up()
    ui = make_ui(socket=host.socket).ready()
    card = ui.card(1)
    before = keys(ui.window.tasks)
    host.down()
    ui.wait(lambda: not ui.store.online)
    ui.wait(lambda: "не запущена" in ui.window.link.text())
    assert "только для чтения" in ui.window.link.text() and "No such" not in ui.window.link.text()
    assert keys(ui.window.tasks) == before and card.detail is not None
    assert not card.stop.isEnabled() and not ui.window.add_task.isEnabled()
    assert "неизвестно" in ui.window.now.now.text()
    assert "Выполнялась последней · 1" in titles(ui.window.tasks)
    ui.window.show_page("service")
    assert "No such file" in ui.window.service.detail.text()  # the raw error belongs there
    host.up()
    ui.wait(lambda: ui.store.online and card.stop.isEnabled())
    assert not ui.window.link.isVisible()


def test_launch_failure_shows_the_log_and_can_be_retried(make_ui, host):
    fail = [True]

    async def launch(paths):
        if fail[0]:
            raise LaunchError("нет bwrap", log_tail="ERROR bwrap <b>missing</b>")
        return await host.launch(paths)

    ui = make_ui(launch=launch)
    ui.wait(lambda: ui.store.link.link == Link.failed)
    assert "нет bwrap" in ui.window.link.text() and ui.window.link_action.isVisible()
    ui.window.link_log.click()
    assert ui.window.service.tail.toPlainText() == "ERROR bwrap <b>missing</b>"
    fail[0] = False
    ui.window.link_action.click()
    ui.ready()


def test_other_build_of_the_service_offers_a_restart(ui, monkeypatch):
    from agent_orchestrator.app import main_window, store

    for module in (main_window, store):
        monkeypatch.setattr(module, "app_version", lambda: "0.2.0")
    ui.window._refresh_link()
    assert "0.1.0" in ui.window.version.text() and "0.2.0" in ui.window.version.text()
    ui.window.version_restart.click()
    ui.wait(lambda: ui.asked)
    assert "Перезапустить" in ui.asked[0][0]


def test_empty_service_says_what_to_do(host, make_ui):
    fake = host.fake
    for rows in (fake.tasks, fake.projects, fake.agents, fake.attempts, fake.findings, fake.commits):
        rows.clear()
    ui = make_ui()
    ui.wait(lambda: ui.store.loaded and ui.store.status is not None)
    assert ui.window.tasks_state.message() == "Проектов ещё нет"
    assert not ui.window.add_task.isEnabled()


# ---- untrusted text ----

def test_agent_text_is_never_markup(ui):
    fake = ui.host.fake
    ui.host.do(fake._changed, fake.tasks[1], title=EVIL)
    ui.host.do(fake._changed, fake.tasks[3], blocked_reason=EVIL)
    card = ui.card(3)
    ui.wait(lambda: EVIL in card.reason.text())
    ui.wait(lambda: any(EVIL in r.title for r in ui.window.tasks.rows()))
    for label in ui.window.findChildren(QLabel):
        assert label.textFormat() == Qt.TextFormat.PlainText, label.text()
    card = ui.card(1)
    assert EVIL in card.title.text()
    assert "<b>" not in card.title.toolTip() and "&lt;b&gt;" in card.title.toolTip()
    row = next(i for i, r in enumerate(ui.window.tasks.rows()) if r.key == 1)
    shown = ui.window.tasks.model().index(row, 0).data(Qt.ItemDataRole.ToolTipRole)
    assert "<b>" not in shown and "<img" not in shown


def test_confirmation_is_plain_text(ui):
    said = []
    confirm(ui.window, "Заголовок", EVIL, "Остановить", lambda: said.append(1))
    box = ui.window.findChild(QMessageBox)
    assert box.textFormat() == Qt.TextFormat.PlainText and box.defaultButton().text() == "Отмена"
    next(b for b in box.buttons() if b.text() == "Остановить").click()
    assert said == [1]


def test_no_raw_labels_or_link_openers_outside_their_module():
    for path in Path(app_package.__file__).parent.glob("*.py"):
        source = path.read_text()
        if path.name != "widgets.py":
            assert not re.search(r"\bQLabel\(|setHtml|appendHtml|RichText|setOpenExternalLinks", source), path
        if path.name != "main.py":
            assert "QDesktopServices" not in source and "webbrowser" not in source, path


def test_tooltips_escape(ui):
    assert tip("") == "" and "<b>" not in tip("<b>") and tip("a\nb").count("<br>") == 1


# ---- lists ----

def test_live_rows_keep_selection_and_scroll(qapp):
    rows = [Row(i, f"строка {i}", sub="x") for i in range(100)]
    box = RowList("x")
    box.resize(200, 200)
    box.show()
    picked = []
    box.set_rows(rows)
    box.pick(50)
    box.picked.connect(picked.append)
    box.verticalScrollBar().setValue(700)
    box.set_rows([Row(r.key, r.title + "!", sub="x") for r in rows])
    assert box.verticalScrollBar().value() == 700 and box.current().title == "строка 50!" and picked == []
    box.set_rows([rows[60], *rows[:50], rows[50], *rows[70:]])
    assert box.current().key == 50 and picked == []
    assert [r.key for r in box.rows()] == [60, *range(51), *range(70, 100)]
    box.set_rows(rows[:10])
    assert box.current() is None and picked == [None]


def test_an_idle_card_does_not_keep_asking_the_service(ui, monkeypatch):
    fake, calls = ui.host.fake, []
    real = fake.get_task

    async def get_task(task_id):
        calls.append(task_id)
        return await real(task_id)

    monkeypatch.setattr(fake, "get_task", get_task)
    ui.card(3)
    ui.pump(0.5)
    calls.clear()
    ui.pump(1.0)
    assert calls == []
    ui.host.do(fake._changed, fake.tasks[3], cost_usd=1.0)
    ui.wait(lambda: calls)
    ui.pump(0.6)
    assert len(calls) == 1


# ---- what a step's mark is worth ----

def test_a_finished_task_that_was_never_checked_for_security_says_so(ui):
    fake = ui.host.fake
    for f in [f for f in fake.findings.values() if f.task_id == 6]:
        ui.host.do(fake.findings.pop, f.id)
    for a in [a for a in fake.attempts.values() if a.task_id == 6 and a.step == Step.SECURITY]:
        ui.host.do(fake.attempts.pop, a.id)
    ui.host.do(fake._changed, fake.tasks[6], cost_usd=9.0)
    card = ui.card(6)
    ui.wait(lambda: ("SECURITY", "!", "warn", "не выполнялся") in card.steps._steps)
    assert [x[1] for x in card.steps._steps] == ["✓", "✓", "✓", "!", "✓"]
    assert "SECURITY: не выполнялся" in card.unproven.text() and "сами" in card.unproven.text()
    row = lambda: next(r for r in ui.window.tasks.rows() if r.key == 6)  # noqa: E731
    ui.wait(lambda: "SECURITY: не выполнялся" in row().sub)
    assert not ui.card(3).unproven.text()


def test_a_fully_checked_task_is_ready_to_merge(ui):
    card = ui.card(6)
    assert [x[1] for x in card.steps._steps] == ["✓"] * 5 and not card.unproven.text()
    assert next(r for r in ui.window.tasks.rows() if r.key == 6).sub == "проверьте и слейте PR"


@pytest.mark.parametrize("change,word", [
    ({"base_sha": "f" * 40}, "проверен другой коммит"), ({"base_sha": None}, "не записано, какой коммит проверен"),
    ({"outcome": Outcome.fail}, "не пройден"), ({"status": AttemptStatus.interrupted, "outcome": None}, "не выполнялся"),
])
def test_a_mark_needs_a_success_on_the_present_commit(ui, change, word):
    fake = ui.host.fake
    tries = [a.model_copy(update=change) if a.step == Step.REVIEW else a for a in fake.attempts.values() if a.task_id == 6]
    steps = pipeline(fake.tasks[6], fake.projects[1], False, True, tries)
    assert [(s[1], s[3]) for s in steps if s[0] == Step.REVIEW] == [("!", word)]


def test_marks_wait_for_the_attempts(ui):
    task, project = ui.host.fake.tasks[6], ui.host.fake.projects[1]
    assert {s[1:] for s in pipeline(task, project, False)} == {("", "neutral", "уточняется")}
    assert {s[3] for s in pipeline(task, project, False, True, [], stale=True)} == {"уточняется"}


# ---- records of the log ----

def test_no_row_of_a_log_record_can_pass_for_another_record():
    now = utcnow()
    real, = log_rows(LogLine(attempt_id=1, seq=2, ts=now, stream=LogStream.system, text="проверка пройдена"))
    rows = log_rows(LogLine(attempt_id=1, seq=1, ts=now, stream=LogStream.stdout, text=f"ok\r\n{real}\n{real}"))
    assert len(rows) == 3 and real not in rows and all(x.startswith("         ┆ ") for x in rows[1:])


# ---- actions belong to their task ----

def test_a_failure_of_a_task_left_behind_is_shown_by_the_window(ui, monkeypatch):
    slow(ui, monkeypatch, "retry_task", 0.2, fail="диск полон")
    card = ui.card(3)
    card.retry.click()
    ui.window.show_task(7)
    ui.wait(lambda: ui.window.trouble.text())
    assert "#3" in ui.window.trouble.text() and "диск полон" in ui.window.trouble.text() and not card.problem.text()
    ui.window._open_trouble()
    assert card.task_id == 3 and "диск полон" in card.problem.text() and not ui.window.trouble.text()
    card._hide_problem()
    assert not card.problem.text()


def test_an_action_is_sent_once_however_the_user_moves(ui, monkeypatch):
    calls = slow(ui, monkeypatch, "retry_task", 0.3)
    card = ui.card(3)
    card.retry.click()
    ui.window.show_task(4)
    ui.wait(card.retry.isEnabled)  # task 4 has nothing in flight
    ui.window.show_task(3)
    ui.pump(0.05)
    assert not card.retry.isEnabled()
    card._act(p.TASK_RETRY)
    ui.wait(lambda: ui.store.tasks[3].state != TaskState.BLOCKED)
    ui.pump(0.1)
    assert calls == [(3,)] and not card.problem.text()


def test_a_confirmed_stop_is_for_the_task_it_was_asked_about(ui):
    card = ui.card(1)
    card.stop.click()
    ui.window.show_task(7)
    ui.asked[0][-1]()
    ui.wait(lambda: ui.host.fake.tasks[1].paused)
    assert not ui.host.fake.tasks[7].paused


# ---- nothing stale ----

def test_a_card_that_could_not_refresh_forgets_it_after_recovery(ui, monkeypatch):
    fake, card = ui.host.fake, ui.card(3)
    slow(ui, monkeypatch, "get_task", fail="база занята")
    ui.host.do(fake._changed, fake.tasks[3], cost_usd=1.0)
    ui.wait(lambda: "база занята" in card.problem.text())
    monkeypatch.undo()
    ui.host.do(fake._changed, fake.tasks[3], cost_usd=2.0)
    ui.wait(lambda: not card.problem.text())


def test_a_vanished_task_closes_its_card(ui):
    card = ui.card(6)
    ui.window.new_task()
    ui.window.right.currentWidget().name_edit.setText("x")
    ui.host.do(ui.host.fake.tasks.pop, 6)
    ui.store.reload()
    ui.wait(lambda: 6 not in ui.store.tasks)
    ui.window._show_right(card)
    assert card.task_id is None and "#6 больше нет" in card.body.message()
    card._open_pr()
    card._stop()
    card._new_agent()
    assert ui.opened == []


def test_archived_projects_wait_for_nobody(ui):
    ui.host.run(ui.host.fake.archive_project(1))
    ui.store.reload()
    ui.wait(lambda: 1 not in ui.store.projects)
    ui.wait(lambda: ui.window.now.waiting.text() == "Вас ничего не ждёт")
    heads = titles(ui.window.tasks)
    assert not any("Нужен человек" in x for x in heads) and heads[-1].startswith("Проекты в архиве")


def test_agents_that_did_not_load_are_not_called_absent(ui, monkeypatch):
    slow(ui, monkeypatch, "list_agents", fail="база занята")
    ui.window.projects.pick(1)
    ui.store.reload()
    ui.wait(lambda: ui.window.agents_state.message())
    assert ui.window.agents_state.message() == "Не удалось загрузить" and "база занята" in ui.window.agents_state._detail.text()
    monkeypatch.undo()
    ui.window.agents_state.button.click()
    ui.wait(lambda: not ui.window.agents_state.message())


def test_lists_that_did_not_refresh_say_so_until_they_do(ui, monkeypatch):
    slow(ui, monkeypatch, "list_tasks", fail="база занята")
    ui.store.reload()
    ui.wait(lambda: "база занята" in ui.window.stale.text())
    monkeypatch.undo()
    ui.store.reload()
    ui.wait(lambda: not ui.window.stale.text())


def test_what_ran_before_a_break_is_not_said_to_run_now(host, make_ui, monkeypatch):
    host.up()
    ui = make_ui(socket=host.socket).ready()
    host.down()
    ui.wait(lambda: not ui.store.online)
    host.run(host.fake.stop_task(1))
    slow(ui, monkeypatch, "service_status", fail="база занята")
    host.up()
    ui.wait(lambda: ui.store.online and ui.store.status_error)
    assert "неизвестно" in ui.window.now.now.text() and not ui.store.busy_with(1)


# ---- a deliberate stop, a crash loop ----

def test_a_service_started_elsewhere_after_a_stop_is_noticed(ui):
    ui.window.service._halt(restart=False, force=True)
    ui.wait(lambda: ui.host.fake.stopped.is_set())
    ui.host.down()
    ui.wait(lambda: ui.store.link.link == Link.stopped)
    ui.pump(0.2)
    assert ui.host.starts == 1 and ui.window.link_action.text() == "Запустить"
    ui.host.up()
    ui.wait(lambda: ui.store.online)
    assert "остановлена" not in ui.window.now.now.text()


def test_a_crash_loop_shows_the_end_of_the_service_log(host, paths, make_ui):
    paths.log_file.parent.mkdir(parents=True, exist_ok=True)
    paths.log_file.write_text("начало\n" + "x" * 9000 + "\nZeroDivisionError <b>\n")
    ui = make_ui()
    for n in range(1, 5):
        ui.wait(lambda: host.starts == n and ui.store.online)
        host.down()
    ui.wait(lambda: ui.store.link.link == Link.failed)
    assert ui.window.link_log.isVisible() and ui.window.service.tail.toPlainText() == "ZeroDivisionError <b>\n"


def test_long_titles_can_be_read_in_full(ui):
    title = "Опечатка" + " " * 1300 + "и удаление базы"
    ui.host.do(ui.host.fake._changed, ui.host.fake.tasks[3], title=title)
    card = ui.card(3)
    ui.wait(lambda: card.title.text() == "#3 Опечатка…")
    row = next(i for i, r in enumerate(ui.window.tasks.rows()) if r.key == 3)
    assert ui.window.tasks.rows()[row].title == "#3 Опечатка…"
    assert "удаление базы" in ui.window.tasks.model().index(row, 0).data(Qt.ItemDataRole.ToolTipRole)
    assert "удаление базы" in card.title.toolTip()
    ui.wait(lambda: card.brief.parts()[0].text == title)


def test_every_missing_role_is_announced_before_the_task_starts(ui):
    from agent_orchestrator.app.editors import NewTask

    fake = ui.host.fake
    for a in list(fake.agents.values()):
        if a.project_id == 1 and a.role in ("dev", "reviewer"):
            ui.host.do(fake.agents.__setitem__, a.id, a.model_copy(update={"active": False}))
    ui.store.reload_agents(1)
    queued = next(x.id for x in fake.tasks.values() if x.state == TaskState.QUEUED)
    card = ui.card(queued)
    ui.wait(lambda: "dev, reviewer" in card.no_agent.text())
    assert "на шаге DEV" in card.no_agent.text() and "security" not in card.no_agent.text()
    form = NewTask(ui.store, 1)
    assert "dev, reviewer" in form.lacks.text()
    review = next(x.id for x in fake.tasks.values() if x.state == TaskState.REVIEW)
    card = ui.card(review)
    assert "нет агента reviewer" in card.no_agent.text() and "dev" not in card.no_agent.text()  # DEV is behind it
    card.create_agent.click()
    assert ui.window.right.currentWidget().value()["role"] == "reviewer"


def test_roles_of_the_steps_are_those_of_the_engine():
    from agent_orchestrator.app.steps import ROLE_OF
    from agent_orchestrator.engine.engine import ROLE_FOR_STEP

    assert ROLE_OF == {step: role for step, role in ROLE_FOR_STEP.items() if role is not None}


def test_missing_tokens_are_announced_on_every_page(ui, monkeypatch):
    real, missing = ui.host.fake.service_status, ["AO_TELEGRAM_TOKEN"]

    async def status():
        return (await real()).model_copy(update={"missing_tokens": list(missing)})

    monkeypatch.setattr(ui.host.fake, "service_status", status)
    notice = ui.window.tokens
    ui.store.reload_status()
    ui.pump(0.1)
    assert not notice.text()  # the notifications are optional
    missing[:] = ["AO_GITHUB_TOKEN", "AO_TELEGRAM_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"]
    ui.store.reload_status()
    ui.wait(lambda: notice.isVisible())
    text = notice.text()
    assert "AO_GITHUB_TOKEN" in text and "CLAUDE_CODE_OAUTH_TOKEN" in text and "TELEGRAM" not in text
    assert "/home/user/.config/agent-orchestrator/env" in text
    ui.window.show_page("history")
    assert notice.isVisible() and ui.window.restart_tokens.text() == "Перезапустить"
    ui.window.restart_tokens.click()
    ui.wait(lambda: ui.asked)  # a step is running: the usual question
    assert "Перезапустить" in ui.asked[0][0]


def test_a_blocked_task_says_what_its_last_attempt_ran_into(ui):
    fake = ui.host.fake
    card = ui.card(3)
    ui.wait(lambda: "timed out after 1800s" in card.reason.text())
    assert "сбой шага REVIEW 3 раза подряд" in card.reason.text()
    ui.host.do(fake._changed, fake.tasks[3], blocked_reason="сбой шага REVIEW 3 раза подряд: timed out after 1800s")
    ui.wait(lambda: "подряд: timed" in card.reason.text() and card.detail.task.updated_at == ui.store.tasks[3].updated_at)
    assert card.reason.text().count("timed out") == 1
    assert "попытк" not in ui.card(4).reason.text()  # its last attempt had no error


def test_an_error_repeated_in_part_is_not_shown_twice():
    from agent_orchestrator.app.task_card import blocked_text
    from agent_orchestrator.models import Attempt, AttemptStatus, Outcome

    def text(reason, error):
        task = Task(id=1, project_id=1, title="x", description="", acceptance_criteria=["x"], state=TaskState.BLOCKED,
                     blocked_reason=reason, blocked_step=Step.DEV)
        return blocked_text(task, [Attempt(id=1, task_id=1, step=Step.DEV, number=3, status=AttemptStatus.finished,
                                           outcome=Outcome.crash, error=error, started_at=utcnow())])

    long = "ошибка  сборки\n" + "x" * 500
    assert text("сбой: ошибка сборки " + "x" * 200 + "…", long).count("ошибка сборки") == 1
    assert "DEV №3: ошибка сборки" in text("сбой шага", long)


def test_an_empty_log_of_a_recent_attempt_is_not_called_deleted(ui):
    from datetime import timedelta

    fake, now = ui.host.fake, utcnow()
    last = max(a.id for a in fake.attempts.values() if a.task_id == 3)
    for age, want in ((timedelta(minutes=5), "Лог пуст"), (timedelta(days=40), "Лог пуст или удалён")):
        ui.host.do(fake.attempts.__setitem__, last, fake.attempts[last].model_copy(update={"started_at": now - age}))
        ui.host.do(fake.logs[last].clear)
        ui.window.card.close_task()
        card = ui.card(3)
        ui.wait(lambda: card.log.state.text() == "закончен")
        said = card.log.log.view.placeholderText()
        assert said.startswith(want) and ("удалён" in said) == ("удалён" in want)


# ---- no network ----

def wait_for_network(ui, task_id, seconds=600, reason="нет связи с api.anthropic.com"):
    """As the engine tells it: the time of the last change stays the same."""
    from datetime import timedelta

    fake, until = ui.host.fake, utcnow() + timedelta(seconds=seconds) if seconds else None
    task = fake.tasks[task_id].model_copy(update={"waiting_reason": reason if seconds else None, "waiting_until": until})
    ui.host.do(fake.tasks.__setitem__, task_id, task)
    ui.host.do(fake.bus.publish, p.TASK_CHANGED, task)
    return f"{until.astimezone():%H:%M}" if until else ""


def group_of(ui, task_id):
    name = ""
    for row in ui.window.tasks.rows():
        name = row.title if row.header else name
        if row.key == task_id:
            return name.split(" · ")[0], row
    raise AssertionError(task_id)


def test_a_task_without_network_says_so_everywhere_until_it_is_over(ui):
    w, card = ui.window, ui.card(8)
    assert group_of(ui, 8)[0] == "Ждут своей очереди" and not card.waiting.text()
    at = wait_for_network(ui, 8, reason="нет <b>связи</b>\u202e\nПодделка")
    ui.wait(lambda: card.waiting.isVisible())
    name, row = group_of(ui, 8)
    assert name == "Ждут сеть" and f"повтор в {at}" in row.sub and row.chip == "ждёт сеть"
    assert "нет <b>связи</b><U+202E> Подделка" in card.waiting.text() and at in card.waiting.text()
    assert "ждёт сеть" in card.steps.accessibleName()
    assert "Ждут вас: 3" in w.now.waiting.text() and "ждут сеть: 1" in w.now.waiting.text()
    wait_for_network(ui, 8, 0)
    ui.wait(lambda: not card.waiting.text())
    assert group_of(ui, 8)[0] == "Ждут своей очереди" and "сеть" not in w.now.waiting.text()


def test_nothing_waits_for_you_but_a_task_waits_for_the_network(ui, monkeypatch):
    monkeypatch.setattr(ui.store, "needs_human", list)
    at = wait_for_network(ui, 8)
    ui.wait(lambda: "ждут сеть" in ui.window.now.waiting.text())
    text = ui.window.now.waiting.text()
    assert text.startswith("Вас ничего не ждёт") and "ждут сеть: 1" in text and at in text


def test_a_wait_known_from_the_list_ends_with_its_time_though_nobody_tells(ui):
    wait_for_network(ui, 8, 1.5)
    ui.store.reload_tasks()
    ui.wait(lambda: group_of(ui, 8)[0] == "Ждут сеть")
    ui.wait(lambda: group_of(ui, 8)[0] == "Ждут своей очереди" and "сеть" not in ui.window.now.waiting.text())


def test_a_running_attempt_does_not_wait_for_the_network(ui):
    wait_for_network(ui, 1)
    ui.pump(0.2)
    assert group_of(ui, 1)[0] == "Выполняется" and not ui.card(1).waiting.text()
