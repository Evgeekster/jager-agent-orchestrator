import asyncio
import json
from pathlib import Path

import pytest

from agent_orchestrator.cli.main import main
from agent_orchestrator.models import AttributionKind
from tests.api.fakes import log_line, make_error

pytestmark = pytest.mark.asyncio

EXAMPLE = Path(__file__).parents[2] / "docs" / "examples" / "project.toml"


@pytest.fixture
def ao(server, sock, capsys):
    """Run the CLI (its own event loop) in a thread against the running test server."""

    async def run(*argv: str) -> tuple[int, str, str]:
        def call() -> int:
            try:
                main(["--socket", str(sock), *argv])
            except SystemExit as e:
                return int(e.code or 0)
            return 0

        code = await asyncio.to_thread(call)
        out = capsys.readouterr()
        return code, out.out, out.err

    return run


async def test_project_list(ao):
    code, out, _ = await ao("project", "list")
    assert code == 0 and "demo" in out and "NAME" in out


async def test_json_output(ao):
    code, out, _ = await ao("--json", "project", "list")
    assert code == 0 and json.loads(out)["projects"][0]["name"] == "demo"


async def test_project_save_from_toml(ao, facade):
    code, out, err = await ao("project", "save", str(EXAMPLE))
    assert code == 0, err
    names = [c[0] for c in facade.calls]
    assert names == ["list_projects", "save_project", "list_agents", "save_agent", "save_agent", "save_agent",
                     "list_agents"]
    project, checks = facade.calls[1][1]
    assert project.name == "my-service" and [c.name for c in checks] == ["tests", "lint"]
    assert [c.position for c in checks] == [0, 1]
    assert [c[1][0].name for c in facade.calls[3:6]] == ["dev", "reviewer", "security"]
    assert "Нет агента безопасности" not in out
    # saving again updates by name instead of duplicating
    facade.calls.clear()
    assert (await ao("project", "save", str(EXAMPLE)))[0] == 0
    assert facade.calls[1][1][0].id == 1
    assert facade.calls[3][1][0].id is not None


async def test_project_save_bad_file(ao, tmp_path):
    bad = tmp_path / "x.toml"
    bad.write_text("[nothing]\n")
    code, _, err = await ao("project", "save", str(bad))
    assert code == 1 and "[project]" in err
    code, _, err = await ao("project", "save", str(tmp_path / "missing.toml"))
    assert code == 1 and "missing.toml" in err


async def test_agent_list_by_name(ao, facade):
    code, _, _ = await ao("agent", "list", "demo")
    assert code == 0 and facade.calls[-1][:2] == ("list_agents", (1,))


async def test_task_list_state(ao, facade):
    code, out, _ = await ao("task", "list", "--state", "REVIEW")
    assert code == 0 and "REVIEW" in out and "Add login" in out


async def test_task_add(ao, facade):
    code, out, _ = await ao("task", "add", "demo", "--title", "T", "--description", "D",
                            "--criterion", "a", "--criterion", "b")
    assert code == 0 and "#9" in out
    assert facade.calls[-1] == ("add_task", (1, "T", "D", ["a", "b"]), {})


async def test_task_show_and_control(ao, facade):
    code, out, _ = await ao("task", "show", "1")
    assert code == 0 and "Add login" in out and "DEV#1" in out and "ao task errors 1" in out
    for verb, call in (("stop", "stop_task"), ("resume", "resume_task"), ("retry", "retry_task")):
        code, out, _ = await ao("task", verb, "2")
        assert code == 0 and "#2" in out and facade.calls[-1][0] == call


async def test_task_show_tells_why_attempts_crashed():
    from agent_orchestrator.api.protocol import TaskDetail
    from agent_orchestrator.cli.main import render_task_detail
    from agent_orchestrator.models import Attempt, Outcome, Step, Task

    task = Task(id=1, project_id=1, title="t", description="d", acceptance_criteria=["c"])
    attempts = [Attempt(id=i, task_id=1, step=Step.DEV, number=i, outcome=Outcome.crash, error=f"why {i}\nmore" + "x" * 5000)
                for i in range(1, 8)] + [Attempt(id=8, task_id=1, step=Step.DEV, number=8, outcome=Outcome.ok)]
    detail = TaskDetail(task=task, attempts=attempts, open_findings=[], open_findings_omitted=0)
    out = render_task_detail(detail.model_dump(mode="json"))
    assert "DEV#7: why 7 more" in out and "why 2" not in out and "2 earlier" in out and len(out) < 5000
    assert "Failures" not in render_task_detail(detail.model_copy(update={"attempts": attempts[-1:]}).model_dump(mode="json"))


async def test_task_errors_table_and_details(ao, facade):
    facade.errors = [
        make_error(),
        make_error(finding_id=2, title="Old bug", attribution=AttributionKind.preexisting,
                   introduced_commit=None, introduced_step=None, introduced_agent_name=None,
                   introduced_agent_role=None, introduced_agent_model=None, introduced_attempt_number=None,
                   file=None, line=None, snippet=None, detail=None, scenario="open /old"),
        make_error(finding_id=3, title="Mystery", attribution=AttributionKind.unknown,
                   introduced_commit=None, introduced_step=None, introduced_agent_name=None,
                   introduced_agent_role=None, introduced_agent_model=None, introduced_attempt_number=None),
    ]
    code, out, _ = await ao("task", "errors", "1")
    assert code == 0
    header, first, second, third = out.splitlines()[:4]
    assert "COMMIT" in header
    for part in ("abcdef1", "dev-1 (dev, sonnet)", "DEV#2", "app/x.py:12", "high", "Null deref"):
        assert part in first
    assert "abcdef1234" not in first  # sha7 only
    assert "существовало до задачи" in second and "Old bug" in second
    assert "не определено" in third
    assert "open /x with empty body" in out and "return a.b" in out and "crashes with TypeError" in out


async def test_task_errors_empty(ao, facade):
    facade.errors = []
    code, out, _ = await ao("task", "errors", "1")
    assert code == 0 and "Ошибок нет" in out


async def test_log_history(ao, facade):
    facade.log_lines = [log_line(i) for i in range(3)]
    code, out, _ = await ao("log", "7")
    assert code == 0 and out.splitlines() == ["[0] line 0", "[1] line 1", "[2] line 2"]


async def test_api_error_exit_code(ao):
    code, out, err = await ao("task", "show", "404")
    assert code == 1 and "no such task" in err and out == ""
    code, _, err = await ao("task", "retry", "409")
    assert code == 1 and "not blocked" in err
    code, _, err = await ao("agent", "list", "ghost")
    assert code == 1 and "ghost" in err


async def test_service_unreachable(tmp_path_factory, capsys):
    path = tmp_path_factory.mktemp("s") / "none.sock"

    def call() -> int:
        try:
            main(["--socket", str(path), "project", "list"])
        except SystemExit as e:
            return int(e.code)
        return 0

    assert await asyncio.to_thread(call) == 1
    assert "служба недоступна" in capsys.readouterr().err


async def test_default_socket_from_env(monkeypatch):
    from agent_orchestrator.cli.main import default_socket

    monkeypatch.setenv("AO_SOCKET", "/tmp/x.sock")
    assert default_socket() == "/tmp/x.sock"
    monkeypatch.delenv("AO_SOCKET")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/7")
    assert default_socket() == "/run/user/7/agent-orchestrator/api.sock"


async def test_log_follow_until_attempt_finishes(ao, facade, bus):
    from agent_orchestrator.api import protocol as p
    from agent_orchestrator.models import Attempt, AttemptStatus, Step

    facade.log_lines = [log_line(0)]

    async def produce():
        await asyncio.sleep(0.3)
        facade.log_lines.append(log_line(1))
        bus.publish(p.LOG, log_line(1))
        bus.publish(p.ATTEMPT_CHANGED,
                    Attempt(id=7, task_id=1, step=Step.DEV, number=1, status=AttemptStatus.finished))

    prod = asyncio.create_task(produce())
    code, out, _ = await asyncio.wait_for(ao("log", "7", "--follow"), 10)
    await prod
    assert code == 0 and out.splitlines() == ["[0] line 0", "[1] line 1"]


async def test_log_follow_on_finished_attempt_exits(ao, facade):
    from agent_orchestrator.models import AttemptStatus

    facade.log_lines = [log_line(0), log_line(1)]
    facade.attempt_status = AttemptStatus.finished
    code, out, _ = await asyncio.wait_for(ao("log", "7", "--follow"), 10)
    assert code == 0 and out.splitlines() == ["[0] line 0", "[1] line 1"]


async def test_project_save_offers_a_security_agent(ao, facade, tmp_path):
    from agent_orchestrator.security.prompt import SECURITY_AGENT_PROMPT

    text = EXAMPLE.read_text()
    without = tmp_path / "p.toml"
    without.write_text(text[: text.rindex("# Mandatory")])
    code, out, _ = await ao("project", "save", str(without))
    assert code == 0 and "Нет агента безопасности" in out and SECURITY_AGENT_PROMPT.splitlines()[0] in out
    without.write_text(text[: text.rindex("# Mandatory")] + out[out.index("[[agents]]"):])  # what it prints can be pasted
    code, out, _ = await ao("project", "save", str(without))
    assert code == 0 and "Нет агента безопасности" not in out
