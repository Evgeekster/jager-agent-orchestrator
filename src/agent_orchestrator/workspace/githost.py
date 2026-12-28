from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel


class PullRequest(BaseModel):
    number: int
    url: str
    branch: str
    state: str


class GitHost(Protocol):
    async def find_open_pr(self, repo: str, branch: str) -> PullRequest | None: ...
    async def create_pr(
        self, repo: str, branch: str, base: str, title: str, body: str
    ) -> PullRequest: ...
