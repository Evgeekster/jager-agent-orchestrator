"""History, error context and the service screen."""
import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.app.session import Link
from agent_orchestrator.app.widgets import Row
from agent_orchestrator.models import EventKind, HistoryKind


@pytest.fixture
def history(ui):
    ui.window.show_page("history")
    page = ui.window.history
    ui.wait(lambda: page._rows)
    return page


def pick(ui, page, title):
    row = next(r for r in page._rows if r.title == title)
    page.list.pick(row.key)
    return row


def error(ui, page, title):
    pick(ui, page, title)
    ui.wait(lambda: page.error.context is not None and page.error.context.error.title == title)
    return page.error


# ---- the list ----

def test_filters(ui, history):
    history.kind.setCurrentIndex(history.kind.findData(HistoryKind.crash.value))
    ui.wait(lambda: len(history._rows) == 4)
    history.clear()
    history.security.setChecked(True)
    ui.wait(lambda: len(history._rows) == 4 and all(r.badge for r in history._rows))
    history.agent.setCurrentIndex(history.agent.findData("reviewer"))
    ui.wait(lambda: history.body.message() == "Ничего не найдено")
    history.body.button.click()
    ui.wait(lambda: len(history._rows) > 10)
    history.project.setCurrentIndex(history.project.findData(2))
    ui.wait(lambda: {r.data.project_id for r in history._rows} == {2})
    history.project.setCurrentIndex(0)
    history.task.setCurrentIndex(history.task.findData(1))
    ui.wait(lambda: {r.data.task_id for r in history._rows} == {1})


def test_pages_are_joined_without_repeats(ui, history):
    for i in range(130):
        ui.host.do(ui.host.fake.add_crash, 7, f"сбой {i}")
    history.reload()
    ui.wait(lambda: history._rows[0].title == "сбой 129" and len(history._rows) == 50)
    while history._cursor is not None:
        before = len(history._rows)
        history._more()
        ui.wait(lambda: len(history._rows) > before)
    names = [r.key for r in history._rows]
    assert len(names) == len(set(names)) == len(ui.host.fake._history())


def test_new_entries_are_offered_without_moving_the_list(ui, history):
    first = history._rows[0].key
    history.list.pick(history._rows[3].key)
    ui.host.do(ui.host.fake.add_crash, 7, "свежий сбой")
    ui.wait(lambda: history.news.text())
    assert history._rows[0].key == first and history.list.current().key == history._rows[3].key
    history.reload()
    ui.wait(lambda: history._rows[0].title == "свежий сбой")
    assert not history.news.text()


def test_failed_load_offers_a_retry(ui, monkeypatch):
    real = ui.host.fake.list_history

    async def broken(**kw):
        raise p.ApiError(p.INTERNAL, "база занята")

    monkeypatch.setattr(ui.host.fake, "list_history", broken)
    ui.window.show_page("history")
    page = ui.window.history
    ui.wait(lambda: page.body.message() == "Не удалось загрузить")
    monkeypatch.setattr(ui.host.fake, "list_history", real)
    page.body.button.click()
    ui.wait(lambda: page._rows)


# ---- error -> commit -> attempt -> actions ----

def test_error_of_the_second_round_leads_to_its_own_commit_and_prompt(ui, history):
    view = error(ui, history, "Доступ к чужой VM")
    fake = ui.host.fake
    second = fake.commits[fake.two_round_attempts[1]]
    assert second.sha[:7] in view.culprit.text() and "DEV №2" in view.culprit.text()
    assert view.commit.commit.sha == second.sha and "raise NotFound" in view.commit.diff.toPlainText()
    assert "Шаг DEV #2" in view.prompt.text.toPlainText()
    assert view.badge.text == "безопасность: authz"
    view.pages.setCurrentWidget(view.events)
    events = view.events
    ui.wait(lambda: events.rows)
    assert {r.data.file for r in events.rows} <= {"api/vms.py"} and "Bash" in events.note.text()
    events.only_file.setChecked(False)
    ui.wait(lambda: any(r.data.tool == "Bash" for r in events.rows))


@pytest.mark.parametrize("title,said,has_commit", [
    ("tests", "Проверенный коммит", True), ("Устаревший комментарий", "существовала до задачи", False),
    ("Неясное имя", "Виновник не установлен", False),
])
def test_nobody_is_blamed_without_proof(ui, history, title, said, has_commit):
    row = pick(ui, history, title)
    view = error(ui, history, title)
    assert said in view.culprit.text() and "Внёс" not in view.culprit.text() and "внёс" not in row.sub
    if has_commit:
        assert "виновник не установлен" in view.culprit.text()
        assert view.pages.tabText(1) == "Проверенный diff" and view.commit.commit is not None
    else:
        assert view.commit.body.message() == "Виновник не установлен"
        assert view.prompt.message() == "Виновник не установлен"
        view.pages.setCurrentWidget(view.events)
        assert view.events.body.message() == "Виновник не установлен"


def test_purged_events_are_called_not_recorded(ui, history):
    fake = ui.host.fake
    ui.host.do(fake.events[fake.two_round_attempts[1]].clear)
    view = error(ui, history, "Доступ к чужой VM")
    view.pages.setCurrentWidget(view.events)
    assert view.events.body.message() == "Не записано"


def test_crash_shows_the_text_and_the_last_actions(ui, history):
    fake = ui.host.fake
    aid = ui.host.do(fake.add_crash, 7, "лимит <b>токенов</b>")
    for i in range(300):
        fake._event(aid, EventKind.text, f"шаг {i}")
    history.reload()
    ui.wait(lambda: history._rows[0].key == ("crash", str(aid)))
    history.list.pick(("crash", str(aid)))
    out = history.attempt.outcome
    ui.wait(lambda: "шаг 299" in out.toPlainText())
    assert "лимит <b>токенов</b>" in out.toPlainText() and "шаг 100" not in out.toPlainText()


def test_attempt_without_history_says_not_recorded(ui):
    card = ui.card(3)
    card.pages.setCurrentWidget(card.attempts)
    card.attempts.items.pick(next(a.id for a in ui.host.fake.attempts.values() if a.task_id == 3))
    view = card.attempt_view
    ui.wait(lambda: view.attempt is not None and view.attempt.step == "DEV")
    assert view.prompt.message() == "Не записано"
    view.pages.setCurrentWidget(view.events)
    ui.wait(lambda: view.events.body.message() == "Не записано")


def test_omitted_entries_are_counted(ui):
    """The fields come with the history stream; until then a model does not have them."""
    from agent_orchestrator.app.details import CommitView, attempt_text

    fake = ui.host.fake
    commit = next(iter(fake.commits.values())).model_copy()
    view = CommitView(ui.bridge)
    view.show_commit(commit)
    assert len(view.files.rows()) == 2
    object.__setattr__(commit, "files_omitted", 40)
    view.show_commit(commit)
    assert view.files.rows()[-1].title == "ещё 40" and "42 файла" in view.info.text()
    attempt = ui.host.run(fake.get_attempt(4))
    assert attempt.input_findings and "ещё" not in attempt_text(attempt)
    object.__setattr__(attempt, "input_findings_omitted", 7)
    assert attempt_text(attempt).endswith("ещё 7")


# ---- the service screen ----

def test_service_screen_names_missing_tokens_and_the_file(ui):
    ui.window.show_page("service")
    page = ui.window.service
    assert "AO_TELEGRAM_TOKEN" in page.tokens.text() and "/home/user/.config/agent-orchestrator/env" in page.tokens.text()
    assert "slirp4netns" in page.problems.text() and page.values["PID"].text() == "4242"


def test_stopping_asks_while_a_step_runs_and_is_not_undone(ui):
    page = ui.window.service
    ui.window.show_page("service")
    page.stop.click()
    ui.wait(lambda: ui.asked)
    assert not ui.host.fake.stopped.is_set()
    ui.asked[0][-1]()
    ui.wait(lambda: ui.host.fake.stopped.is_set())
    ui.host.down()
    ui.wait(lambda: ui.store.link.link == Link.stopped)
    ui.pump(0.2)
    assert ui.host.starts == 1 and "остановлена" in ui.window.now.now.text()
    page.start.click()
    ui.wait(lambda: ui.store.online)


def test_explicit_socket_has_no_start_or_restart(host, make_ui):
    host.up()
    ui = make_ui(socket=host.socket).ready()
    ui.window.show_page("service")
    assert not ui.window.service.restart.isVisible() and not ui.window.service.start.isVisible()
    assert ui.window.service.stop.isEnabled()


def test_service_notes_are_not_mistaken_for_agent_text(ui):
    from agent_orchestrator.app.details import EventsView

    ui.host.do(ui.host.fake._event, 1, EventKind.text, "запись остановлена: 20 МБ", "orchestrator")
    ui.host.do(ui.host.fake._event, 1, EventKind.text, "запись остановлена: 20 МБ")
    view = EventsView(ui.bridge)
    view.show_attempt(1)
    ui.wait(lambda: view.rows)
    note, text = view.rows[-2:]
    assert note.title == "Заметка службы" and note.chip == "не от агента"
    assert text.title == "Текст" and not text.chip
    view.list.pick(note.key)
    assert view.payload.toPlainText().startswith("[Заметка службы, не текст агента]")


def test_actions_of_a_running_attempt_keep_coming(ui):
    fake = ui.host.fake
    running = fake.running_attempt().id
    ui.host.do(fake.events[running].clear)
    card = ui.card(1)
    card.pages.setCurrentWidget(card.attempts)
    view, events = card.attempt_view, card.attempt_view.events
    ui.wait(lambda: view.attempt is not None and view.attempt.id == running)
    view.pages.setCurrentWidget(events)
    ui.wait(lambda: events.body.message() == "Действий пока нет")
    ui.host.do(fake._event, running, EventKind.text, "первое")
    events.body.button.click()
    ui.wait(lambda: [r.sub for r in events.rows] == ["первое"] and events.more.text() == "Проверить новые")
    ui.host.do(fake._event, running, EventKind.text, "второе")
    events.more.click()
    ui.wait(lambda: len(events.rows) == 2)
    ui.host.do(fake._event, running, EventKind.text, "последнее")
    ui.host.run(fake.stop_task(1))  # the attempt ends: the rest comes by itself
    ui.wait(lambda: len(events.rows) == 3 and events.more.isHidden())


def test_filter_chosen_offline_is_applied_after_reconnecting(host, make_ui):
    host.up()
    ui = make_ui(socket=host.socket).ready()
    ui.window.show_page("history")
    page = ui.window.history
    ui.wait(lambda: page._rows)
    host.down()
    ui.wait(lambda: not ui.store.online)
    page.security.setChecked(True)
    assert "не применён" in page.problem.text() and len(page._rows) > 4
    host.up()
    ui.wait(lambda: len(page._rows) == 4 and not page.problem.text())


@pytest.fixture
def context(ui):
    def get(title):
        fid = next(f.id for f in ui.host.fake.findings.values() if f.title == title)
        return ui.host.run(ui.host.fake.error_context(fid))
    return get


def shown(ui, context):
    view = ui.window.history.error
    view.show_context(context)
    view.pages.setCurrentWidget(view.events)
    return view.events


def test_incomplete_recording_is_said(ui, context):
    c = context("Доступ к чужой VM")
    assert "не полностью" not in shown(ui, c).note.text()
    ui.window.history.error.context = None
    object.__setattr__(c, "events_incomplete", True)
    events = shown(ui, c)
    assert "не полностью" in events.note.text() and not events.head.isHidden()


def test_checked_commit_that_did_not_touch_the_file(ui, context):
    c = context("tests")
    ui.window.show_page("history")
    # the commit changed docs/schema.png without a named action (Bash): that must not be denied
    for file, want in (("other.py", "Коммит не менял этот файл."), ("docs/schema.png", "Правки через Bash")):
        ui.window.history.error.context = None
        events = shown(ui, c.model_copy(update={"error": c.error.model_copy(update={"file": file})}))
        ui.wait(lambda: events.body.message() == "Действий с этим файлом нет")
        assert events.body._detail.text().startswith(want)


def test_errors_left_out_by_the_service_are_counted(ui):
    card = ui.card(1)
    errors = ui.host.run(ui.host.fake.task_errors(1))
    detail = card.detail.model_copy()
    object.__setattr__(detail, "open_findings_omitted", 10)
    card._loaded(detail, errors, 12, [])
    assert card.pages.tabText(1) == "Ошибки 13 из 16"
    assert card.errors.items.rows()[-1].title.startswith("ещё 12")
