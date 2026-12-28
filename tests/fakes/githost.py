from __future__ import annotations

from agent_orchestrator.workspace.githost import PullRequest


class FakeGitHost:
    """In-memory GitHost; records every call as (method, args)."""

    def __init__(self) -> None:
        self.prs: list[tuple[str, PullRequest]] = []  # (repo, pr)
        self.calls: list[tuple[str, tuple]] = []

    async def find_open_pr(self, repo: str, branch: str) -> PullRequest | None:
        self.calls.append(("find_open_pr", (repo, branch)))
        for r, pr in self.prs:
            if r == repo and pr.branch == branch and pr.state == "open":
                return pr
        return None

    async def create_pr(self, repo: str, branch: str, base: str, title: str, body: str) -> PullRequest:
        self.calls.append(("create_pr", (repo, branch, base, title, body)))
        number = len(self.prs) + 1
        pr = PullRequest(number=number, url=f"https://github.com/{repo}/pull/{number}", branch=branch, state="open")
        self.prs.append((repo, pr))
        return pr
