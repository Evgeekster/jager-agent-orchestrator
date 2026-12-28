"""TEST-ONLY GitHost: records pull requests as JSON in a file. Selected by config `githost = "fake-file"`.

Lets end-to-end tests run the real service without GitHub. Never used unless the config asks for it.
"""

from __future__ import annotations

import json
from pathlib import Path

from agent_orchestrator.workspace.githost import PullRequest


class FileGitHost:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load(self) -> list[dict]:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return []

    async def find_open_pr(self, repo: str, branch: str) -> PullRequest | None:
        for rec in self._load():
            if rec["repo"] == repo and rec["branch"] == branch and rec["state"] == "open":
                return PullRequest(number=rec["number"], url=rec["url"], branch=branch, state="open")
        return None

    async def create_pr(self, repo: str, branch: str, base: str, title: str, body: str) -> PullRequest:
        records = self._load()
        number = sum(1 for r in records if r["repo"] == repo) + 1
        pr = PullRequest(number=number, url=f"https://github.invalid/{repo}/pull/{number}", branch=branch, state="open")
        records.append({"repo": repo, "number": number, "url": pr.url, "branch": branch, "state": "open",
                        "base": base, "title": title, "body": body})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(records, ensure_ascii=False, indent=2))
        return pr
