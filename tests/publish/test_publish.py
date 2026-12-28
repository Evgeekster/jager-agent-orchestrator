import json

import httpx
import pytest

from agent_orchestrator.models import FindingIn, Outcome, Severity
from agent_orchestrator.publish import GitHostError, GitHubHost, publish
from tests.fakes.githost import FakeGitHost
from tests.workspace.conftest import *  # noqa: F401,F403  (fixtures)
from tests.workspace.conftest import make_attempt, sh


@pytest.fixture
async def ready(workspace, project, task, snapshot, clone):
    (clone.path / "feature.txt").write_text("feature\n")
    task.head_commit = await workspace.checkpoint(project, task, make_attempt(), snapshot, clone.base_commit)
    return clone


MINOR = [
    FindingIn(severity=Severity.medium, title="Неясное имя", scenario="имя вводит в заблуждение", file="a.py", line=3),
    FindingIn(severity=Severity.low, title="Опечатка", scenario="в комментарии"),
]


async def test_publish_pushes_and_creates_pr(workspace, project, task, ready, git_remote):
    host = FakeGitHost()
    res = await publish(workspace, host, project, task, MINOR)
    assert res.outcome is Outcome.ok and res.pr_url == "https://github.com/owner/demo/pull/1"
    assert res.head_commit == sh(git_remote, "git", "rev-parse", "refs/heads/ao/task-7").strip()
    (method, args) = host.calls[-1]
    repo, branch, base, title, body = args
    assert (method, repo, branch, base, title) == ("create_pr", "owner/demo", "ao/task-7", "main", task.title)
    assert task.description in body and "- работает" in body
    assert "## Замечания" in body and "Неясное имя" in body and "`a.py:3`" in body and "Опечатка" in body


async def test_publish_without_minor_findings_has_no_remarks_section(workspace, project, task, ready):
    host = FakeGitHost()
    await publish(workspace, host, project, task, [])
    assert "Замечания" not in host.calls[-1][1][4]


async def test_publish_is_idempotent(workspace, project, task, ready):
    host = FakeGitHost()
    first = await publish(workspace, host, project, task, [])
    second = await publish(workspace, host, project, task, [])
    assert first.pr_url == second.pr_url and len(host.prs) == 1
    assert [c[0] for c in host.calls].count("create_pr") == 1


async def test_publish_git_failure_is_crash_not_exception(workspace, project, task, ready):
    project.remote_url = "/nonexistent/remote.git"
    res = await publish(workspace, FakeGitHost(), project, task, [])
    assert res.outcome is Outcome.crash and res.error


async def test_publish_host_failure_is_crash(workspace, project, task, ready):
    class Broken(FakeGitHost):
        async def find_open_pr(self, repo, branch):
            raise GitHostError("boom")

    res = await publish(workspace, Broken(), project, task, [])
    assert res.outcome is Outcome.crash and res.error == "boom"


# --- GitHubHost over httpx.MockTransport --------------------------------------------------

def host_with(handler, token="ghp_SECRET123"):
    return GitHubHost(token, httpx.AsyncClient(transport=httpx.MockTransport(handler)))


PR_JSON = {"number": 5, "html_url": "https://github.com/o/r/pull/5", "state": "open", "head": {"ref": "ao/task-7"}}


async def test_github_find_open_pr():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=[PR_JSON])

    pr = await host_with(handler).find_open_pr("o/r", "ao/task-7")
    req = seen[0]
    assert (req.method, req.url.path) == ("GET", "/repos/o/r/pulls")
    assert dict(req.url.params) == {"head": "o:ao/task-7", "state": "open"}
    assert req.headers["authorization"] == "Bearer ghp_SECRET123"
    assert (pr.number, pr.url, pr.branch, pr.state) == (5, "https://github.com/o/r/pull/5", "ao/task-7", "open")


async def test_github_find_returns_none_when_empty():
    assert await host_with(lambda r: httpx.Response(200, json=[])).find_open_pr("o/r", "b") is None


async def test_github_create_pr():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(201, json=PR_JSON)

    pr = await host_with(handler).create_pr("o/r", "ao/task-7", "main", "T", "B")
    assert (seen[0].method, seen[0].url.path) == ("POST", "/repos/o/r/pulls")
    assert json.loads(seen[0].content) == {"title": "T", "head": "ao/task-7", "base": "main", "body": "B"}
    assert pr.number == 5


async def test_github_errors_never_contain_token():
    def echoing(req):
        return httpx.Response(422, json={"message": f"bad credentials ghp_SECRET123 {req.headers['authorization']}"})

    with pytest.raises(GitHostError) as e:
        await host_with(echoing).create_pr("o/r", "b", "main", "T", "B")
    assert "422" in str(e.value) and "ghp_SECRET123" not in str(e.value)

    def boom(req):
        raise httpx.ConnectError(f"cannot reach with {req.headers['authorization']}")

    with pytest.raises(GitHostError) as e2:
        await host_with(boom).find_open_pr("o/r", "b")
    assert "ghp_SECRET123" not in str(e2.value) and "ConnectError" in str(e2.value)


@pytest.mark.parametrize("body", [{"unexpected": 1}, [{"number": 1}], "not a list"])
async def test_github_malformed_2xx_is_host_error(body):
    h = host_with(lambda r: httpx.Response(200, json=body))
    with pytest.raises(GitHostError):
        await h.find_open_pr("o/r", "b")
    with pytest.raises(GitHostError):
        await h.create_pr("o/r", "b", "main", "T", "B")


async def test_github_non_json_2xx_is_host_error():
    with pytest.raises(GitHostError):
        await host_with(lambda r: httpx.Response(200, text="<html>")).find_open_pr("o/r", "b")


async def test_github_empty_token_does_not_mangle_messages():
    with pytest.raises(GitHostError) as e:
        await host_with(lambda r: httpx.Response(500, json={"message": "oops"}), token="").find_open_pr("o/r", "b")
    assert str(e.value).endswith("oops")


async def test_publish_malformed_host_response_is_crash(workspace, project, task, ready):
    host = host_with(lambda r: httpx.Response(200, json={"bad": 1}))
    res = await publish(workspace, host, project, task, [])
    assert res.outcome is Outcome.crash and res.error


def test_pr_body_lists_a_re_reported_finding_once():
    from agent_orchestrator.models import Task
    from agent_orchestrator.publish.publish import build_body

    task = Task(id=1, project_id=1, title="t", description="d", acceptance_criteria=["c"])
    again = MINOR[0].model_copy(update={"scenario": "сказано другими словами"})
    body = build_body(task, [MINOR[0], MINOR[1], again, MINOR[1]])
    assert body.count("Неясное имя") == 1 and body.count("Опечатка") == 1


async def test_github_error_text_is_redacted_before_it_is_cut():
    body = "x" * 490 + "ghp_SECRET123"
    with pytest.raises(GitHostError) as e:
        await host_with(lambda r: httpx.Response(500, text=body)).find_open_pr("o/r", "b")
    assert "ghp_" not in str(e.value)


async def test_an_unreachable_github_is_told_from_a_refusal(workspace, project, task, ready):
    def lost(request):
        raise httpx.ConnectError("no route")

    async with httpx.AsyncClient(transport=httpx.MockTransport(lost)) as client:
        res = await publish(workspace, GitHubHost("t" * 20, client), project, task, [])
    assert res.outcome is Outcome.crash and res.offline and "нет связи с GitHub" in res.error
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403, json={}))) as client:
        assert not (await publish(workspace, GitHubHost("t" * 20, client), project, task, [])).offline
