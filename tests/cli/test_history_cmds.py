"""`ao history`, `ao commit show`, `ao errors show` against FakeService."""
import asyncio
import json
import shlex

import pytest

from agent_orchestrator.api.server import ApiServer
from agent_orchestrator.cli.history_cmds import plain
from agent_orchestrator.cli.main import main
from agent_orchestrator.models import AttributionKind, HistoryKind, Severity, Step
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
    assert "не найден" in await ao("history", "--project", "nope", code=1)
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
    assert full.diff.rstrip() in out and "обрезан" not in out
    big = max(fake.commits.values(), key=lambda c: len(c.diff))
    assert "diff обрезан" in await ao("commit", "show", big.sha)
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
    assert out.count("не записано") >= 3


# ---- the terminal ----

def test_plain_keeps_text_and_drops_control_characters():
    assert plain("\x1b[31;1mкрасный\x1b[0m\tтаб\nстрока") == "красный\tтаб\nстрока"
    assert plain("a\x1b]0;title\x07b\x1b(0c\rd\x08e\x7ff\x9b31mg\x85h\x00") == "a]0;titleb(0cdefgh"
    assert plain("\x1b\x1b[31m[2J") == "[2J"
    assert plain("a\u202eb\u2066c") == "a<U+202E>b<U+2066>c"  # reordering would show another text than the file has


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
