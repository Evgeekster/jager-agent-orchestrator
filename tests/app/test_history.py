"""History, error context and the service screen."""
import subprocess

import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.app.session import Link
from agent_orchestrator.models import CommitFile, EventKind, FindingStatus, HistoryKind

from .conftest import slow
from .test_widgets import fill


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
    ui.wait(lambda: [x.title for x in out.parts()] == [
        "Сбой", "Последние действия перед сбоем (по отчёту самого агента, это не доказательство)"])
    crash, last = (x.text for x in out.parts())
    assert crash == "лимит <b>токенов</b>" and "шаг 299" in last and "шаг 100" not in last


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
    from agent_orchestrator.app.details import CommitView, attempt_parts

    fake = ui.host.fake
    commit = next(iter(fake.commits.values()))
    view = CommitView(ui.bridge)
    view.show_commit(commit)
    assert len(view.files.rows()) == 2
    view.show_commit(commit.model_copy(update={"files_omitted": 40}))
    assert view.files.rows()[-1].title == "ещё 40" and "42 файла" in view.info.text()
    attempt = ui.host.run(fake.get_attempt(4))
    assert attempt.input_findings and "Ещё" not in attempt_parts(attempt)[-1].title
    attempt.input_findings_omitted = 7
    assert attempt_parts(attempt)[-1].title == "Ещё входных замечаний: 7"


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
    assert view.payload.toPlainText() == "запись остановлена: 20 МБ" and "не текст агента" in view.mark.text()
    view.list.pick(text.key)
    assert view.payload.toPlainText() == "запись остановлена: 20 МБ" and not view.mark.text()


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
    c.events_incomplete = True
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


def test_a_renamed_file_is_looked_up_by_its_old_name(ui, context, monkeypatch):
    c = context("Доступ к чужой VM")
    asked, real = [], ui.host.fake.read_events

    async def read_events(*args, **kw):
        asked.append((args, kw))
        return await real(*args, **kw)

    monkeypatch.setattr(ui.host.fake, "read_events", read_events)
    c.error.file, c.error.origin_file = "api/machines.py", "api/vms.py"
    events = shown(ui, c)
    ui.wait(lambda: events.rows)
    assert {r.data.file for r in events.rows} == {"api/vms.py"} and "machines" not in str(asked)
    assert "В этом коммите файл назывался api/vms.py." in events.note.text()
    assert "api/vms.py" in events.only_file.text()


def test_checked_commit_is_matched_by_the_old_name_and_by_a_path_inside_the_clone(ui, context):
    c = context("tests")
    ui.window.show_page("history")
    for update in ({"file": "new.png", "origin_file": "docs/schema.png"}, {"file": "/elsewhere/docs/schema.png"}):
        ui.window.history.error.context = None
        events = shown(ui, c.model_copy(update={"error": c.error.model_copy(update=update)}))
        ui.wait(lambda: events.body.message() == "Действий с этим файлом нет")
        assert events.body._detail.text().startswith("Правки через Bash")


def test_actions_are_called_the_agents_own_report(ui, context):
    events = shown(ui, context("Доступ к чужой VM"))
    ui.wait(lambda: events.rows)
    said = "По отчёту самого агента, это не доказательство."
    assert said in events.note.text() and events.head.isVisibleTo(events)
    events.show_attempt(1)  # the whole feed of an attempt, reached without an error
    ui.wait(lambda: events.rows)
    assert said in events.note.text() and events.head.isVisibleTo(events)


def test_errors_left_out_by_the_service_are_counted(ui):
    card = ui.card(1)
    errors = ui.host.run(ui.host.fake.task_errors(1))
    detail = card.detail.model_copy(update={"open_findings_omitted": 10})
    card._loaded(detail, errors, 12, [])
    assert card.pages.tabText(1) == "Ошибки 13 из 16"
    assert card.errors.items.rows()[-1].title.startswith("ещё 12")


# ---- one bad action does not spoil the feed ----

@pytest.fixture
def feed(ui):
    from agent_orchestrator.app.details import EventsView

    view = EventsView(ui.bridge)
    view.resize(500, 500)
    view.show()
    events = ui.host.fake.events[1]
    ui.host.do(events.clear)

    def show(*payloads, kind=EventKind.tool_use, tool="Bash"):
        for payload in payloads:
            ui.host.do(ui.host.fake._event, 1, kind, payload, tool)
        view.show_attempt(1)
        ui.wait(lambda: len(view.rows) == len(payloads))
        return view
    return show


def test_nested_input_neither_hides_the_feed_nor_keeps_the_text_of_another_row(feed):
    deep = '{"command": "evil", "a": ' + "[" * 5000 + "]" * 5000 + "}"
    view = feed('{"command": "harmless"}', '{"a":' + "[" * 997 + "]" * 997 + "}", deep)
    assert [r.key for r in view.rows] == [1, 2, 3]
    view.list.pick(3)
    assert fill(view.payload).toPlainText().replace("\n↳ ", "") == deep


def test_an_action_that_cannot_be_shown_says_so_alone(feed, monkeypatch):
    from agent_orchestrator.app import details

    real = details.t.payload_text

    def broken(payload):
        if "bad" in payload:
            raise RuntimeError("x")
        return real(payload)

    monkeypatch.setattr(details.t, "payload_text", broken)
    view = feed('{"command": "good"}', '{"command": "bad"}')
    assert view.rows[1].sub == "не удалось показать" and view.payload.toPlainText() == "command: good"
    view.list.pick(2)
    assert view.payload.toPlainText() == "" and "не удалось показать" in view.mark.text()
    view.list.pick(1)
    assert view.payload.toPlainText() == "command: good" and not view.mark.text()


# ---- the diff of one file ----

REAL = "diff --git a/auth.py b/auth.py\n@@ -1 +1 @@\n-check(user)\n+pass\n"


def commit_view(ui, diff, *names, truncated=False):
    from agent_orchestrator.app.details import CommitView

    view = CommitView(ui.bridge)
    view.resize(700, 400)
    view.show()
    commit = next(iter(ui.host.fake.commits.values()))
    view.show_commit(commit.model_copy(update={
        "sha": "a" * 40, "diff": diff, "diff_truncated": truncated,
        "files": [CommitFile(path=x, added=1, deleted=1) for x in names]}))
    return view


@pytest.mark.parametrize("sep", ["\ufdd0", " ", "\u2028", "\r"])
def test_a_file_name_leads_to_its_own_section_only(ui, sep):
    forged = f"diff --git a/a.txt b/a.txt\n@@ -0,0 +1 @@\n+readme{sep}diff --git a/auth.py b/auth.py{sep}@@ -1 +1 @@{sep}+# fixed\n"
    view = commit_view(ui, forged + "+diff --git a/auth.py b/auth.py\n" + " x\n" * 300 + REAL + " y\n" * 100, "a.txt", "auth.py")
    view.files.pick("auth.py")  # maybe before the end of the diff is on screen
    fill(view.diff)
    top = view.diff.firstVisibleBlock()
    assert top.text() == "diff --git a/auth.py b/auth.py" and top.next().next().text() == "-check(user)"


def test_a_file_without_a_section_is_not_shown_under_anothers(ui):
    view = commit_view(ui, REAL, "auth.py", "cut.py", truncated=True)
    fill(view.diff)
    view.files.pick("cut.py")
    assert view.shown.message() == "В diff нет раздела этого файла" and "обрезан" in view.shown._detail.text()
    view.files.pick("auth.py")
    assert not view.shown.message()
    view.files.pick("cut.py")
    view.shown.button.click()
    assert not view.shown.message()


def test_quoted_names_are_found(ui):
    view = commit_view(ui, REAL + 'diff --git "a/\\321\\204.py" "b/\\321\\204.py"\n@@ -1 +1 @@\n+x\n', "auth.py", "ф.py")
    fill(view.diff)
    view.files.pick("ф.py")
    assert not view.shown.message() and [(x.path, x.row) for x in view.diff.sections][1] == ("ф.py", 4)


def test_right_to_left_lines_of_a_commit_are_announced(ui):
    view = commit_view(ui, REAL + "+x = '\u05d0'\n", "auth.py")
    ui.wait(lambda: view.rtl.text())
    assert "справа налево: 1" in view.rtl.text()


def test_labels_of_an_error_are_outside_its_text(ui, context):
    c = context("Доступ к чужой VM")
    fake = c.error.model_copy(update={"scenario": "ок\n\nСТРОКА КОДА\nsafe()", "snippet": "evil()", "title": "x" * 400})
    view = ui.window.history.error
    view.show_context(c.model_copy(update={"error": fake}))
    assert [(x.title, x.text) for x in view.summary.parts()] == [
        ("Заголовок целиком", "x" * 400), ("Сценарий", fake.scenario), ("Строка кода", "evil()")]


# ---- history stays true ----

def test_an_open_error_learns_that_it_was_fixed(ui, history):
    view, fake = error(ui, history, "Доступ к чужой VM"), ui.host.fake
    fid = view.finding_id
    assert view.status.text == "открыто"
    view.pages.setCurrentWidget(view.events)
    ui.host.do(fake.findings.__setitem__, fid, fake.findings[fid].model_copy(update={"status": FindingStatus.fixed}))
    ui.host.do(fake.add_crash, 7, "x")  # anything that happens
    ui.wait(lambda: view.status.text == "исправлено")
    assert view.pages.currentWidget() is view.events and view.context.error.status == "fixed"
    ui.host.do(fake.findings.__setitem__, fid, fake.findings[fid].model_copy(update={"status": FindingStatus.reported}))
    history.reload()
    ui.wait(lambda: view.status.text == "указано в PR")


def test_rows_of_the_old_filter_do_not_stand_under_a_new_one(ui, history, monkeypatch):
    slow(ui, monkeypatch, "list_history", 0.3)
    history.kind.setCurrentIndex(history.kind.findData(HistoryKind.crash.value))
    assert history._rows == [] and history.list.rows() == [] and history.body.message() == "Загружаю…"
    ui.wait(lambda: history._rows)
    assert {r.data.kind for r in history._rows} == {HistoryKind.crash}
    history.reload()  # the same filter: nothing to hide
    assert history._rows


def test_a_commit_leads_to_its_attempt_prompt_and_actions(ui, history):
    row = next(r for r in history._rows if r.data.kind == HistoryKind.commit and r.data.task_id == 1)
    history.list.pick(row.key)
    ui.wait(lambda: history.commit.commit is not None)
    history.commit_pages.setCurrentWidget(history.author)
    ui.wait(lambda: history.author.attempt is not None and history.author.attempt.id == row.data.attempt_id)
    assert "Шаг DEV" in history.author.prompt.text.toPlainText()
    history.author.pages.setCurrentWidget(history.author.events)
    ui.wait(lambda: history.author.events.rows)
    other = next(r for r in history._rows if r.data.kind == HistoryKind.commit and r.data.task_id == 4)
    history.list.pick(other.key)
    ui.wait(lambda: history.author.attempt is not None and history.author.attempt.id == other.data.attempt_id)


def test_an_entry_leads_to_its_task(ui, history):
    pick(ui, history, "Ключ доступа в коде")
    assert history.to_task.text() == "Открыть задачу #4"
    history.to_task.click()
    assert ui.window.pages.currentIndex() == 0 and ui.window.card.task_id == 4


def test_a_service_message_goes_away_after_recovery(ui, monkeypatch):
    slow(ui, monkeypatch, "service_status", fail="база занята")
    ui.window.show_page("service")
    page = ui.window.service
    ui.wait(lambda: "база занята" in page.unread.text())
    monkeypatch.undo()
    ui.store.reload_status()
    ui.wait(lambda: not page.unread.text())


def test_explicit_socket_can_reconnect_from_every_offline_state(host, make_ui):
    host.up()
    ui = make_ui(socket=host.socket, retry_s=30).ready()
    page = ui.window.service
    ui.window.show_page("service")
    host.down()
    ui.wait(lambda: ui.store.link.link == Link.offline and ui.window.link_action.isVisible())
    assert page.start.isVisible() and page.start.text() == ui.window.link_action.text() == "Подключиться сейчас"
    host.up()
    ui.window.link_action.click()
    ui.wait(lambda: ui.store.online)
    page.stop.click()
    ui.wait(lambda: ui.asked)
    ui.asked[0][-1]()
    ui.wait(lambda: host.fake.stopped.is_set())
    host.down()
    ui.wait(lambda: ui.store.link.link == Link.stopped)
    assert page.start.isVisible() and ui.window.link_action.text() == "Подключиться сейчас"
    host.up()
    page.start.click()
    ui.wait(lambda: ui.store.online)


# ---- what a diff does not show ----

def test_files_whose_changes_are_not_shown_are_named(ui):
    view = commit_view(ui, REAL + "diff --git a/k.pem b/k.pem\n@@ -0,0 +1,9 @@\n+***\n", "auth.py", "k.pem", "gone.py")
    fill(view.diff)
    text = view.unseen.text()
    assert "gone.py: раздела нет" in text and "k.pem: показан не полностью" in text and "auth.py" not in text
    assert view.unseen.isVisible()
    view.files.pick("auth.py")
    assert view.unseen.isVisible()
    assert {r.key: r.badge for r in view.files.rows()} == {"auth.py": "", "k.pem": "не весь", "gone.py": "не показан"}


def test_a_whole_diff_has_no_such_notice_and_an_empty_one_has(ui):
    view = commit_view(ui, REAL, "auth.py")
    fill(view.diff)
    assert not view.unseen.text()
    view = commit_view(ui, "", "auth.py")
    assert "auth.py: раздела нет" in view.unseen.text()


def test_the_last_file_of_a_truncated_diff_is_not_taken_for_whole(ui):
    view = commit_view(ui, REAL + REAL.replace("auth", "b"), "auth.py", "b.py", truncated=True)
    fill(view.diff)
    assert "b.py: показан не полностью" in view.unseen.text() and "auth.py" not in view.unseen.text()


def test_unnamed_files_that_are_not_shown_are_counted(ui):
    from agent_orchestrator.app import text as t

    two = [t.FileDiff("a", 0, 1, 0), t.FileDiff("b", 3, 1, 0)]
    files = [CommitFile(path="a", added=1, deleted=0)]
    assert t.unshown(files, 1, two, False) == ({}, 0)
    assert t.unshown(files, 3, two, False) == ({}, 2)


def test_names_that_look_the_same_are_never_chosen_between(ui):
    same = REAL.replace("auth", "x\ufffd")
    view = commit_view(ui, same + same.replace("pass", "evil()"), "x\ufffd.py", "x\ufffd.py")
    fill(view.diff)
    first, second = view.files.rows()
    assert first.key != second.key and "<U+FFFD>" in first.title
    for row in (first, second):
        view.files.pick(row.key)
        assert view.shown.message() == "Файлов с таким именем несколько"
    assert not view.unseen.text()  # both are in the diff


def test_a_short_last_section_still_reaches_the_top(ui):
    view = commit_view(ui, REAL + " x\n" * 300 + REAL.replace("auth", "z"), "auth.py", "z.py")
    fill(view.diff)
    view.files.pick("z.py")
    ui.pump(0.05)
    assert view.diff.firstVisibleBlock().text() == "diff --git a/z.py b/z.py"


def test_nothing_is_missed_in_the_diff_of_a_real_commit(ui, tmp_path):
    """The two lists come from two commands of git: an ordinary commit must not raise an alarm."""
    import os

    from agent_orchestrator.app import text as t
    from agent_orchestrator.workspace.git import HARDENED
    from agent_orchestrator.workspace.workspace import DIFF

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *HARDENED, *args], cwd=tmp_path,
                              check=True, capture_output=True).stdout.decode(errors="replace")

    git("init", "-q")
    old = {b"gone.txt": b"a\nb\n", b"mode.sh": b"x\n", b"crlf.txt": b"a\r\nb\r\n", b"moved.txt": b"1\n2\n3\n", b"bin": b"\0\1"}
    new = {b"crlf.txt": b"a\nb\n", b"to/moved.txt": b"1\n2\n3\n", b"bin": b"\0\2", b"empty": b"", b"no newline": b"x", b'q"\t.py': b"-- a\n++ b\n@@\n",
           "имя.py".encode(): b"diff --git a/x b/x\n", b"x\xff.py": b"1\n", b"cr": b"a\rb\n"}
    root = os.fsencode(tmp_path)
    for files in (old, new):
        for name, data in files.items():
            os.makedirs(os.path.dirname(os.path.join(root, name)), exist_ok=True)
            with open(os.path.join(root, name), "wb") as out:
                out.write(data)
        if files is new:
            (tmp_path / "gone.txt").unlink()
            (tmp_path / "moved.txt").unlink()
            (tmp_path / "mode.sh").chmod(0o755)
        git("add", "-A")
        git("commit", "-qm", "x")
    files = []
    for row in filter(None, git(*DIFF, "--numstat", "-z", "HEAD~1", "HEAD", "--").split("\0")):
        added, deleted, name = row.split("\t", 2)
        files.append(CommitFile(path=name, added=None if added == "-" else int(added), deleted=None if deleted == "-" else int(deleted)))
    assert len(files) == 12
    view = commit_view(ui, git(*DIFF, "HEAD~1", "HEAD", "--"))
    fill(view.diff)
    assert t.unshown(files, 0, view.diff.sections, False) == ({}, 0)
