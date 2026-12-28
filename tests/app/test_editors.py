"""Forms: what can be saved, and that edits are not lost."""
import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.app.editors import MODELS
from agent_orchestrator.models import Check, Role, Step


@pytest.fixture
def window(ui):
    return ui.window


def open_project(ui, project_id=1):
    ui.window.edit_project(project_id)
    editor = ui.window.right.currentWidget()
    ui.wait(lambda: editor._checks is not None)
    return editor


# ---- new task ----

def test_new_task_needs_a_title_and_a_criterion(ui, window):
    window.new_task()
    form = window.right.currentWidget()
    assert not form.save.isEnabled() and "критерий" in form.why.text()
    form.name_edit.setText("Резервные копии")
    form.criteria.setPlainText(" \n\n")
    assert not form.save.isEnabled() and "критерий" in form.why.text() and "название" not in form.why.text()
    form.criteria.setPlainText("Копия создаётся\n\n  Старые удаляются ")
    assert form.save.isEnabled()
    form.save.click()
    ui.wait(lambda: window.card.task_id == 14)
    task = ui.host.fake.tasks[14]
    assert task.acceptance_criteria == ["Копия создаётся", "Старые удаляются"]
    assert window.right.currentWidget() is window.card and window._drafts == {}


# ---- drafts ----

def test_edits_survive_live_updates_navigation_and_a_reconnect(host, make_ui):
    host.up()
    ui = make_ui(socket=host.socket).ready()
    window = ui.window
    window.new_task()
    form = window.right.currentWidget()
    form.name_edit.setText("Черновик")
    window.show_task(3)
    assert "Новая задача" in window.drafts.text() and window.drafts.isVisible()
    ui.host.run(ui.host.fake.retry_task(3))
    ui.host.down()
    ui.wait(lambda: not ui.store.online)
    assert not form.save.isEnabled()
    ui.host.up()
    ui.wait(lambda: ui.store.online)
    window._back_to_draft()
    assert window.right.currentWidget() is form and form.name_edit.text() == "Черновик"
    assert not window.drafts.isVisible()


def test_untouched_form_is_closed_quietly(window):
    window.new_task()
    window.show_task(3)
    assert window._drafts == {} and not window.drafts.isVisible()


def test_closing_with_edits_warns_once_without_a_dialog(ui, window):
    window.new_task()
    window.right.currentWidget().name_edit.setText("Черновик")
    assert not window.close() and window.isVisible() and "ещё раз" in window.drafts.text()
    assert window.close() and ui.asked == []
    assert ui.host.server is not None  # the service keeps running


# ---- project ----

def test_project_shows_saved_checks_and_keeps_them(ui):
    editor = open_project(ui)
    assert editor.checks.rows() == [("tests", "make test", "600")]
    editor.protected.setPlainText("Makefile\n.github/*\ntests/")
    editor.save.click()
    ui.wait(lambda: not editor.dirty() and not editor._busy)
    fake = ui.host.fake
    assert fake.projects[1].protected_paths == ["Makefile", ".github/*", "tests/"]
    assert [(c.name, c.command) for c in fake.checks[1]] == [("tests", "make test")]


@pytest.mark.parametrize("how", ["pending", "failed"])
def test_project_cannot_be_saved_before_its_checks_are_known(ui, monkeypatch, how):
    """project.save replaces all checks: a form that does not know them must not be able to erase them."""
    import asyncio

    fake, real = ui.host.fake, ui.host.fake.list_checks
    gate = ui.host.do(asyncio.Event)

    async def list_checks(project_id):
        if how == "failed" and not gate.is_set():
            raise p.ApiError(p.INTERNAL, "база занята")
        await gate.wait()
        return await real(project_id)

    monkeypatch.setattr(fake, "list_checks", list_checks)
    ui.window.edit_project(1)
    editor = ui.window.right.currentWidget()
    editor.repo.setText("owner/renamed")
    ui.pump(0.2)
    assert editor.dirty() and not editor.save.isEnabled() and not editor.checks.isEnabled()
    if how == "failed":
        assert "база занята" in editor.checks_state.text()
    editor._save(force=True)  # not even past the button
    ui.pump(0.1)
    assert fake.projects[1].repo == "owner/cloud-emulator" and len(fake.checks[1]) == 1
    ui.host.do(gate.set)
    if how == "failed":
        editor._load()
    ui.wait(lambda: editor.save.isEnabled())
    assert editor.checks.rows() == [("tests", "make test", "600")] and editor.repo.text() == "owner/renamed"
    editor.save.click()
    ui.wait(lambda: fake.projects[1].repo == "owner/renamed")
    assert [c.command for c in fake.checks[1]] == ["make test"]


def test_mandatory_steps_are_locked_and_unsupported_ones_must_go(ui):
    editor = open_project(ui, 2)
    assert {s for s, box in editor.steps.items() if box.isEnabled()} == {Step.TESTS, Step.QA}
    editor.repo.setText("owner/x")
    assert not editor.save.isEnabled() and "TESTS и QA" in editor.why.text()
    editor.steps[Step.TESTS].setChecked(False)
    editor.steps[Step.QA].setChecked(False)
    assert editor.save.isEnabled()
    editor.save.click()
    ui.wait(lambda: Step.QA not in ui.host.fake.projects[2].enabled_steps)
    assert Step.SECURITY in ui.host.fake.projects[2].enabled_steps


def test_empty_protected_paths_warn(ui):
    editor = open_project(ui)
    assert not editor.unprotected.text()
    editor.protected.setPlainText("")
    assert "изменить тесты" in editor.unprotected.text()


def test_checks_are_validated_and_ordered(ui):
    editor = open_project(ui)
    checks = editor.checks
    checks.set_rows([("tests", "make test", "600"), ("lint", "", "60")])
    assert "имя и команда" in editor.why.text()
    checks.set_rows([("tests", "make test", "много"), ("lint", "make lint", "60")])
    assert "Таймаут" in editor.why.text()
    checks.set_rows([("tests", "make test", "600"), ("lint", "make lint", "60")])
    checks.table.setCurrentCell(1, 0)
    checks.up.click()
    editor.save.click()
    ui.wait(lambda: len(ui.host.fake.checks[1]) == 2)
    assert [(c.name, c.timeout_s) for c in ui.host.fake.checks[1]] == [("lint", 60), ("tests", 600)]


def test_change_made_elsewhere_is_not_overwritten_silently(ui):
    editor = open_project(ui)
    fake = ui.host.fake
    editor.branch.setText("develop")
    ui.host.do(fake.checks.__setitem__, 1, [Check(id=9, project_id=1, position=0, name="new", command="new")])
    editor.save.click()
    ui.wait(lambda: editor.conflict.text())
    assert fake.checks[1][0].name == "new" and fake.projects[1].base_branch == "main"
    editor.reload()
    ui.wait(lambda: editor.checks.rows() == [("new", "new", "600")])
    assert editor.branch.text() == "main" and not editor.dirty()


def test_service_refusal_is_shown_and_edits_stay(ui):
    editor = open_project(ui)
    editor.remote.setText("-oops")
    editor.save.click()
    ui.wait(lambda: editor.notice.text())
    assert "remote_url" in editor.notice.text() and editor.remote.text() == "-oops" and editor.dirty()


def test_new_project_can_be_edited_again_after_saving(ui, window):
    window.edit_project(None)
    editor = window.right.currentWidget()
    editor.name_edit.setText("Bad Name")
    assert "Имя" in editor.why.text()
    for edit, value in ((editor.name_edit, "fresh"), (editor.repo, "o/fresh"),
                        (editor.remote, "https://github.com/o/fresh.git")):
        edit.setText(value)
    editor.save.click()
    ui.wait(lambda: 3 in ui.store.projects and not editor.dirty())
    editor.branch.setText("dev")
    editor.save.click()
    ui.wait(lambda: ui.host.fake.projects[3].base_branch == "dev")
    assert len(ui.host.fake.projects) == 3


# ---- agent ----

def test_agent_edit_and_sidebar_mark(ui, window):
    window._open_agent(1)
    editor = window.right.currentWidget()
    assert window.projects.current().key == 1 and window.agents.current().key == 1
    editor.prompt.setPlainText("Новый промпт")
    editor.save.click()
    ui.wait(lambda: ui.host.fake.agents[1].prompt == "Новый промпт" and not editor.dirty())
    assert ui.host.fake.agents[1].timeout_s == 1800
    window.show_task(1)
    assert window.agents.current() is None


def test_read_only_roles_cannot_get_write_tools(ui, window):
    window.new_agent(1)
    editor = window.right.currentWidget()
    assert editor.value()["model"] == MODELS[0]
    editor.role.setCurrentIndex(editor.role.findData(Role.reviewer))
    assert not editor.tools["Bash"].isEnabled() and "Bash" not in editor.value()["allowed_tools"]
    assert "reviewer" in editor.replaces.text()
    editor.name_edit.setText("r2")
    editor.prompt.setPlainText("x")
    editor.other.setText("Bash(ls)")
    assert not editor.save.isEnabled() and "Bash" in editor.why.text()


def test_buttons_ask_for_a_project_when_all_are_shown(ui, window):
    from PySide6.QtWidgets import QMenu

    assert window.project_id is None and window.add_agent.isEnabled() and window.add_agent.text() == "+ Агент…"
    window.add_agent.click()
    menu = window.add_agent.findChild(QMenu)
    assert [a.text() for a in menu.actions()] == ["cloud-emulator", "demo-shop"]
    menu.actions()[1].trigger()
    menu.close()
    assert window.right.currentWidget().project_id == 2 and window.project_id == 2
    assert window.add_agent.text() == "+ Агент"
