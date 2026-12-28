"""GitHost over the GitHub REST API. The token lives only in the Authorization header."""

from __future__ import annotations

from collections.abc import Callable

import httpx

from agent_orchestrator.security.redact import Redactor
from agent_orchestrator.workspace.githost import PullRequest

API = "https://api.github.com"
MESSAGE_MAX = 500


class GitHostError(RuntimeError):
    offline = False


class GitHostUnreachable(GitHostError):
    offline = True


class GitHubHost:
    def __init__(self, token: str, client: httpx.AsyncClient, redact: Callable[[str], str] | None = None) -> None:
        self._redact = redact or Redactor([token]).redact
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
        except httpx.TransportError as e:
            raise GitHostUnreachable(f"нет связи с GitHub ({method} {path}): {type(e).__name__}") from None
        except httpx.HTTPError as e:
            raise GitHostError(f"GitHub {method} {path} failed: {type(e).__name__}") from None
        if resp.status_code >= 400:
            try:
                message = str(resp.json().get("message", ""))
            except (ValueError, AttributeError):
                message = resp.text
            message = self._redact(message)[:MESSAGE_MAX]
            raise GitHostError(f"GitHub {method} {path} returned {resp.status_code}: {message}")
        try:
            return resp.json()
        except ValueError:
            raise GitHostError(f"GitHub {method} {path} returned a non-JSON body") from None

    @staticmethod
    def _pr(data: object) -> PullRequest:
        try:
            return PullRequest(
                number=data["number"], url=data["html_url"], branch=data["head"]["ref"], state=data["state"]
            )
        except (KeyError, TypeError, ValueError):  # ValidationError is a ValueError
            raise GitHostError("GitHub returned an unexpected pull request shape") from None

    async def find_open_pr(self, repo: str, branch: str) -> PullRequest | None:
        owner = repo.split("/", 1)[0]
        data = await self._request("GET", f"/repos/{repo}/pulls", params={"head": f"{owner}:{branch}", "state": "open"})
        if not isinstance(data, list):
            raise GitHostError("GitHub returned an unexpected pull request list")
        prs = [pr for pr in map(self._pr, data) if pr.branch == branch]
        return prs[0] if prs else None

    async def create_pr(self, repo: str, branch: str, base: str, title: str, body: str) -> PullRequest:
        data = await self._request(
            "POST", f"/repos/{repo}/pulls", json={"title": title, "head": branch, "base": base, "body": body}
        )
        return self._pr(data)
