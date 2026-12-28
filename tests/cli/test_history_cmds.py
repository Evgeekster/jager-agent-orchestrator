"""`ao history`, `ao commit show`, `ao errors show` against FakeService."""
import asyncio
import json
import shlex

import pytest

from agent_orchestrator.api.protocol import ErrorList
from agent_orchestrator.api.server import ApiServer
from agent_orchestrator.cli.history_cmds import render_events
from agent_orchestrator.cli.main import main
from agent_orchestrator.history.events import SERVICE
from agent_orchestrator.models import AttributionKind, EventKind, HistoryKind, Severity, Step
from agent_orchestrator.textsafe import plain
from tests.fakes.fake_service import FakeService


@pytest.fixture
def fake():
    return FakeService()


@pytest.fixture
async def ao(sock, fake, capsys):
    srv = ApiServer(sock, fake, fake.bus)
    await srv.start()

    async def run(*argv, code=0):
        def call():
            with pytest.raises(SystemExit) as e:
                main(["--socket", str(sock), *map(str, argv)])
            return e.value.code

        got = await asyncio.to_thread(call)
        out = capsys.readouterr()
        assert got == code, out.err
        return out.out if code == 0 else out.err

    yield run
    await srv.stop()


async def finding(fake, kind, step=None):
    return [e for t in fake.tasks for e in await fake.task_errors(t)
            if e.attribution == kind and step in (None, e.attempt_step)][0]


# ---- history ----

async def test_history_lists_all_kinds(ao, fake):
    out = await ao("history", "--limit", 200)
    for word in ("коммит", "замечание", "сбой", "api/vms.py", "безопасность"):
        assert word in out
    assert "--cursor" not in out


async def test_history_filters_and_next_page(ao, fake):
    first = await ao("history", "--limit", 2)
    cursor = shlex.split(first.strip().splitlines()[-1])[-1]
    page = await fake.list_history(limit=4)
    second = json.loads(await ao("--json", "history", "--limit", 2, "--cursor", cursor))
    assert [i["ref"] for i in second["items"]] == [i.ref for i in page.items[2:]]

    async def items(*argv):
        return json.loads(await ao("--json", "history", "--limit", 200, *argv))["items"]

    name = fake.projects[1].name
    assert {i["project_id"] for i in await items("--project", name)} == {1}
    assert {i["project_id"] for i in await items("--project", 2)} <= {2}
    assert {i["task_id"] for i in await items("--task", fake.two_round_task)} == {fake.two_round_task}
    assert {i["kind"] for i in await items("--kind", "crash")} == {"crash"}
    assert all(i["agent_name"] == "dev" for i in await items("--agent", "dev"))
    assert all(i["security"] for i in await items("--security"))
    error = await ao("history", "--project", "nope", code=1)
    assert "не найден" in error and "архив" in error and "id" in error
    assert await ao("history", "--task", 9999) == "История пуста.\n"


async def test_next_page_hint_repeats_the_filters(ao, fake):
    out = await ao("history", "--limit", 1, "--agent", "dev", "--kind", "commit")
    hint = out.strip().splitlines()[-1]
    assert "--agent dev" in hint and "--kind commit" in hint and "--limit 1" in hint


# ---- commit ----

async def test_commit_show(ao, fake):
    c = (await fake.list_commits(fake.two_round_task))[1]
    full = await fake.get_commit(c.sha)
    out = await ao("commit", "show", c.sha[:8].upper())
    for text in (c.sha, c.parent, c.agent_name, c.subject, f"попытка #{c.attempt_id}", c.files[0].path, "двоичный"):
        assert text in out
    assert full.diff.rstrip() in out and "обрезан" not in out and "не показаны" not in out
    big = max(fake.commits.values(), key=lambda c: len(c.diff))
    assert "Diff (обрезан" in await ao("commit", "show", big.sha)
    assert "not_found" in await ao("commit", "show", "0" * 40, code=1)


# ---- errors ----

async def test_error_show_leads_to_the_second_round(ao, fake):
    e = await finding(fake, AttributionKind.blame, Step.SECURITY)
    ctx = await fake.error_context(e.finding_id)
    out = await ao("errors", "show", e.finding_id)
    for text in (e.title, e.scenario, f"{e.file}:{e.line}", ctx.commit.sha, ctx.commit.subject, "DEV#2",
                 ctx.introduced_by.prompt.splitlines()[-1], ctx.commit.diff.splitlines()[-1],
                 ctx.introduced_by.input_findings[0].title, "Edit", "Bash"):
        assert text in out, text
    assert '"make test"' not in out  # not about this file ...
    everything = await ao("errors", "show", e.finding_id, "--events")
    assert '"make test"' in everything  # ... but the whole attempt is one flag away
    raw = json.loads(await ao("--json", "errors", "show", e.finding_id, "--events"))
    assert raw["error"]["finding_id"] == e.finding_id and len(raw["events"]) == len(fake.events[ctx.introduced_by.id])


async def test_error_without_a_proven_culprit(ao, fake):
    checked = await ao("errors", "show", (await finding(fake, AttributionKind.checked_commit)).finding_id)
    assert "проверенный коммит, виновник не установлен" in checked and "Внёс:" not in checked
    old = await ao("errors", "show", (await finding(fake, AttributionKind.preexisting)).finding_id)
    assert "существовало до задачи" in old and "Промпт" not in old
    unknown = await ao("errors", "show", (await finding(fake, AttributionKind.unknown)).finding_id)
    assert "виновник не установлен" in unknown and "Diff" not in unknown


async def test_unrecorded_parts_are_named(ao, fake):
    e = await finding(fake, AttributionKind.blame, Step.SECURITY)
    fake.prompts.pop(e.introduced_attempt_id)
    fake.commits[e.introduced_attempt_id] = None
    fake.events[e.introduced_attempt_id] = []
    out = await ao("errors", "show", e.finding_id)
    assert out.count("не записано") >= 2


async def test_file_that_matches_nothing_is_not_called_untouched(ao, fake):
    by = fake.two_round_attempts[1]
    for file in ("renamed.py", "/clone/renamed.py"):
        fid = fake._find(by, Severity.high, "t", AttributionKind.blame, by=by, file=file, line=1)
        out = await ao("errors", "show", fid)
        assert "не совпало с файлами" in out and "--events" in out and ": нет" not in out
    fid = fake._find(by, Severity.high, "t", AttributionKind.blame, by=by, file="api/vms.py", line=1)
    fake.events[by] = [e for e in fake.events[by] if e.file is None]  # edited through Bash
    out = await ao("errors", "show", fid)
    assert "не совпало" not in out and "Действия с этим файлом: не найдены" in out and "Bash" in out


async def test_only_a_proven_culprit_gets_the_rename_hint(ao, fake):
    by = fake.two_round_attempts[1]
    fid = fake._find(by, Severity.high, "t", AttributionKind.checked_commit, by=by, file="other.py", line=1)
    out = await ao("errors", "show", fid)
    assert "Коммит не менял этот файл" in out and "переименовать" not in out


async def test_unknown_match_is_not_called_a_rename(ao, fake):
    by = fake.two_round_attempts[1]
    fake.commits[by].files_omitted = 5
    fid = fake._find(by, Severity.high, "t", AttributionKind.blame, by=by, file="/clone/api/vms.py", line=1)
    out = await ao("errors", "show", fid)
    assert "список файлов коммита неполон" in out and "переименовать" not in out and "--events" in out


@pytest.mark.parametrize("flag", [True, False])
async def test_incomplete_recording_is_mentioned(ao, fake, flag):
    e = await finding(fake, AttributionKind.blame, Step.SECURITY)
    real = fake.error_context

    async def context(finding_id):
        return (await real(finding_id)).model_copy(update={"events_incomplete": flag, "file_events": []})

    fake.error_context = context
    assert ("записаны не полностью" in await ao("errors", "show", e.finding_id)) is flag


@pytest.mark.parametrize("shown", [100, 3, 0])
async def test_a_shortened_list_of_actions_says_so(ao, fake, monkeypatch, shown):
    e = await finding(fake, AttributionKind.blame, Step.SECURITY)
    for _ in range(120):
        fake._event(e.introduced_attempt_id, EventKind.text, "more", file=e.file)
    real = fake.error_context

    async def cut(finding_id):  # what the service does when the rest does not fit
        ctx = await real(finding_id)
        return ctx.model_copy(update={"file_events": ctx.file_events[:shown]})

    monkeypatch.setattr(fake, "error_context", cut)
    out = await ao("errors", "show", e.finding_id)
    assert (f"Показаны первые {shown}" if shown else "не поместились") in out and "не найдены" not in out


async def test_complete_list_of_actions_has_no_such_note(ao, fake):
    out = await ao("errors", "show", (await finding(fake, AttributionKind.blame, Step.SECURITY)).finding_id)
    assert "Показаны первые" not in out and "не поместились" not in out


async def test_commit_known_only_from_the_finding(ao, fake):
    e = await finding(fake, AttributionKind.blame, Step.SECURITY)
    fake.commits[e.introduced_attempt_id] = None
    out = await ao("errors", "show", e.finding_id)
    assert e.introduced_commit in out and e.commit_subject in out and "diff не записан" in out


async def test_omitted_inputs_and_files_are_counted(ao, fake):
    e = await finding(fake, AttributionKind.blame, Step.SECURITY)
    c = fake.commits[e.introduced_attempt_id]
    c.files_omitted = 41
    c.files[0].path = "… ещё файлов: 3"  # a file may really be called that
    real = fake.error_context

    async def omitted(finding_id):
        ctx = await real(finding_id)
        ctx.introduced_by.input_findings_omitted = 17
        return ctx

    fake.error_context = omitted
    out = await ao("errors", "show", e.finding_id)
    assert "ещё замечаний: 17" in out and "Файлы (ещё 41 не показаны):" in out and "  … ещё файлов: 3  +2 -0" in out


# ---- the terminal ----

def test_plain_shows_what_a_terminal_would_act_on_or_hide():
    assert plain("красный\tтаб\nстрока") == "красный\tтаб\nстрока"
    assert plain("\x1b[31mred\x1b[0m") == "<U+001B>[31mred<U+001B>[0m"
    assert plain("a\rb\x08c\x7fd\x9b31me\x00") == "a<U+000D>b<U+0008>c<U+007F>d<U+009B>31me<U+0000>"
    assert plain("a\u202eb\u2066c\u200bd\ufeff\u00ad\U000e0041") == (
        "a<U+202E>b<U+2066>c<U+200B>d<U+FEFF><U+00AD><U+E0041>")
    assert plain("a\u2028b\u2029c") == "a<U+2028>b<U+2029>c"


def test_plain_shows_blank_letters_and_stray_selectors():
    assert plain("a\u3164b\u115f\u1160\u2800\uffa0") == "a<U+3164>b<U+115F><U+1160><U+2800><U+FFA0>"
    assert plain("a\ufe0f \ufe00\U000e0101") == "a<U+FE0F> <U+FE00><U+E0101>"
    assert plain("a\u200db \U0001f600\u200dx \u2800\ufe0f") == "a<U+200D>b \U0001f600<U+200D>x <U+2800><U+FE0F>"
    assert plain("\u2764\ufe0f\ufe0f") == "\u2764\ufe0f<U+FE0F>"


@pytest.mark.parametrize("emoji", [
    "Готово ✅", "Внимание \u26a0\ufe0f!", "Люблю \u2764\ufe0f", "1\ufe0f\u20e3 шаг", "\U0001f468\u200d\U0001f4bb код",
    "\U0001f9d1\U0001f3fd\u200d\U0001f680", "\U0001f3f3\ufe0f\u200d\U0001f308", "\U0001f1f7\U0001f1fa", "\u2194\ufe0f", "\u203c\ufe0f",
])
def test_plain_leaves_ordinary_emoji_alone(emoji):
    assert plain(emoji) == emoji == plain(plain(emoji))


def test_nothing_in_a_payload_can_pass_for_a_service_mark():
    def event(seq, payload, **kw):
        return {"seq": seq, "ts": "2026-01-01T00:00:00+00:00", "kind": "text", "tool": None, "file": None,
                "payload": payload, "truncated": False, **kw}

    out = render_events([
        event(1, "done\n[обрезано при записи]\r[9] x\u2028[обрезано при записи]"), event(2, "long", truncated=True),
        event(3, "запись остановлена", tool=SERVICE, truncated=True),
        event(4, "запись остановлена"),
    ]).splitlines()
    assert [ln for ln in out if ln.startswith("[обрезано")] == ["[обрезано при записи]"]
    assert out.index("[обрезано при записи]") == out.index("    long") + 1
    assert any("<U+000D>" in ln and ln.startswith("    ") for ln in out)
    assert [ln for ln in out if "запись остановлена" in ln] == ["[запись остановлена]", "    запись остановлена"]


async def test_agent_text_cannot_drive_the_terminal(ao, fake):
    evil = "\x1b]52;c;ZXZpbA==\x07\x1b[2J\x9b31m\r"
    by = fake.two_round_attempts[1]
    fid = fake._find(fake.two_round_attempts[1], Severity.high, "t" + evil + "\n#99 поддельная строка",
                     AttributionKind.blame, by=by, file="a\n" + evil, line=1, scenario=evil, detail=evil)
    fake.commits[by].diff += evil
    fake.commits[by].subject += evil
    fake.prompts[by] = ("p" + evil, [fid])
    for argv in (("history", "--limit", 200), ("errors", "show", fid, "--events"), ("commit", "show", fake.commits[by].sha)):
        out = await ao(*argv)
        assert not [ch for ch in out if ch not in "\n\t" and (ord(ch) < 32 or 127 <= ord(ch) < 160)]
    rows = (await ao("history", "--limit", 200)).splitlines()
    assert not any(r.startswith("#99") for r in rows)
    assert len([i for i in (await fake.list_history(limit=200)).items if i.kind == HistoryKind.finding]) == len(
        [r for r in rows if " замечание " in r])


@pytest.mark.parametrize("flags", [(), ("--events",)])
async def test_actions_are_the_agents_own_report(ao, fake, flags):
    e = await finding(fake, AttributionKind.blame)
    assert "по отчёту самого агента, это не доказательство" in await ao("errors", "show", e.finding_id, *flags)


async def test_old_name_of_a_renamed_file(ao, fake):
    by = fake.two_round_attempts[1]
    fid = fake._find(by, Severity.high, "t", AttributionKind.blame, by=by, file="renamed.py", line=1)
    real, asked = fake.error_context, []

    async def context(finding_id):
        ctx = await real(finding_id)
        ctx.error.origin_file = "api/vms.py"
        return ctx

    events = fake.read_events

    async def read_events(attempt_id, *a, **kw):
        asked.append(kw.get("file") or (a[2] if len(a) > 2 else None))
        return await events(attempt_id, *a, **kw)

    fake.error_context, fake.read_events = context, read_events
    out = await ao("errors", "show", fid)
    assert "В этом коммите файл назывался api/vms.py." in out and "не совпало" not in out
    assert asked == ["api/vms.py"]


async def test_errors_left_out_of_the_reply_are_counted(ao, fake, monkeypatch):
    task = fake.two_round_task
    detail, errors = fake.get_task, fake.task_errors

    async def cut_detail(task_id):
        d = await detail(task_id)
        return d.model_copy(update={"open_findings": [], "open_findings_omitted": 7})

    async def cut_errors(task_id):
        kept = ErrorList((await errors(task_id))[:1])
        kept.omitted = 12
        return kept

    monkeypatch.setattr(fake, "get_task", cut_detail)
    monkeypatch.setattr(fake, "task_errors", cut_errors)
    assert "Open findings: 7 " in await ao("task", "show", task)
    assert "не показано: 12" in await ao("task", "errors", task)
