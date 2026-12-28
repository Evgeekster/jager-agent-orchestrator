"""GitHost over the GitHub REST API. The token lives only in the Authorization header."""

from __future__ import annotations

import httpx

from agent_orchestrator.workspace.githost import PullRequest

API = "https://api.github.com"


class GitHostError(RuntimeError):
    pass


class GitHubHost:
    def __init__(self, token: str, client: httpx.AsyncClient) -> None:
        self._token = token
        self._client = client

    async def _request(self, method: str, path: str, **kwargs) -> object:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        try:
            resp = await self._client.request(method, f"{API}{path}", headers=headers, **kwargs)
        except httpx.HTTPError as e:
            raise GitHostError(f"GitHub {method} {path} failed: {type(e).__name__}") from None
        if resp.status_code >= 400:
            try:
                message = str(resp.json().get("message", ""))
            except (ValueError, AttributeError):
                message = resp.text[:200]
            message = message.replace(self._token, "***")
            raise GitHostError(f"GitHub {method} {path} returned {resp.status_code}: {message}")
        return resp.json()

    @staticmethod
    def _pr(data: dict) -> PullRequest:
        return PullRequest(
            number=data["number"], url=data["html_url"], branch=data["head"]["ref"], state=data["state"]
        )

    async def find_open_pr(self, repo: str, branch: str) -> PullRequest | None:
        owner = repo.split("/", 1)[0]
        data = await self._request("GET", f"/repos/{repo}/pulls", params={"head": f"{owner}:{branch}", "state": "open"})
        prs = [self._pr(d) for d in data if d["head"]["ref"] == branch]
        return prs[0] if prs else None

    async def create_pr(self, repo: str, branch: str, base: str, title: str, body: str) -> PullRequest:
        data = await self._request(
            "POST", f"/repos/{repo}/pulls", json={"title": title, "head": branch, "base": base, "body": body}
        )
        return self._pr(data)
