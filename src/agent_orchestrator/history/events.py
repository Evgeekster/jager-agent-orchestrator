"""Agent actions out of `claude --output-format stream-json`: what was said, called and returned."""

from __future__ import annotations

import json
import posixpath
from collections.abc import Iterable
from typing import Any

from agent_orchestrator.models import AttemptEventIn, EventKind

# The tools that name the file they touch. Bash does not: its edits have no file in the history.
_FILE_KEY = {
    "Read": "file_path", "Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
}
PATH_MAX = 4096
NAME_MAX = 200  # characters of a tool name or a call id
LINE_MAX_CHARS = 4 * 1024 * 1024
LINE_MAX_EVENTS = 100
OPEN_CALLS_MAX = 1000
# `tool` of the notes the service itself leaves among the actions. An agent's text never has a tool, so no agent can
# sign a text event with it.
SERVICE = "orchestrator"


def _clean(text: str) -> str:
    """JSON may carry lone surrogates, which neither SQLite nor the socket can encode."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _str(value: Any) -> str | None:
    return _clean(value) if isinstance(value, str) else None


def _name(value: Any) -> str | None:
    text = _str(value)
    return text and text[:NAME_MAX]


def _json(value: Any) -> str:
    return _clean(json.dumps(value, ensure_ascii=False))


def repo_path(path: Any, root: str | None) -> str | None:
    """`path` relative to the repository at `root`; None if it is not a file inside it."""
    if not isinstance(path, str) or not path or len(path) > PATH_MAX:
        return None
    path = posixpath.normpath(path)
    if path.startswith("/"):
        if root is None or not posixpath.isabs(root):
            return None
        path = posixpath.relpath(path, posixpath.normpath(root))
    if path == "." or path == ".." or path.startswith("../"):
        return None
    return _clean(path)


def clone_dir(task_id: int) -> str:
    """Name of the directory of a task's clone, see `Workspace.clone_path`."""
    return f"task-{task_id}"


def resolve_file(path: str, changed: Iterable[str], task_id: int, *, complete: bool = True) -> str | None:
    """The repo-relative name of the file a finding calls `path`; None rather than a guess at another file.

    A relative path is exact, and so is one inside the task's clone. An absolute path from elsewhere is matched with
    the files `changed` by the commit, the longest name first, but only if that list is `complete`.
    """
    if not path.startswith("/"):
        return repo_path(path, None)
    path = posixpath.normpath(path)
    _, inside, rest = path.partition(f"/{clone_dir(task_id)}/")
    if inside:
        return repo_path(rest, None)
    matches = [f for f in changed if path.endswith("/" + f)] if complete else []
    return max(matches, key=len, default=None)


def _result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return _clean(content)
    if not isinstance(content, list):
        return _json(content)
    parts = []
    for block in content:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(_clean(block["text"]))
        elif isinstance(block, dict) and isinstance(source := block.get("source"), dict) and "data" in source:
            parts.append(f"[{_str(source.get('media_type')) or 'binary'}: содержимое не записано]")
        else:
            parts.append(_json(block))
    return "\n".join(parts)


def _event(block: Any, role: str, root: str | None) -> AttemptEventIn | None:
    kind = block.get("type") if isinstance(block, dict) else None
    if role == "assistant" and kind == "text":
        text = _str(block.get("text"))
        return AttemptEventIn(kind=EventKind.text, payload=text) if text else None
    if role == "assistant" and kind == "tool_use":
        tool, tool_input = _name(block.get("name")), block.get("input")
        path = tool_input.get(_FILE_KEY.get(tool or "", "")) if isinstance(tool_input, dict) else None
        return AttemptEventIn(kind=EventKind.tool_use, tool=tool, file=repo_path(path, root),
                              tool_use_id=_name(block.get("id")), payload=_json(tool_input))
    if role == "user" and kind == "tool_result":
        return AttemptEventIn(kind=EventKind.tool_result, tool_use_id=_name(block.get("tool_use_id")),
                              payload=_result_text(block.get("content")))
    return None


def service_note(text: str) -> AttemptEventIn:
    return AttemptEventIn(kind=EventKind.text, tool=SERVICE, payload=text)


def _parse(line: str, root: str | None) -> tuple[dict, list[AttemptEventIn], str | None]:
    """The message, the actions in it, and what could not be read, if anything."""
    if not line.strip():
        return {}, [], None
    if len(line) > LINE_MAX_CHARS:  # parsed JSON can take twenty times the memory of its text
        return {}, [], f"строка не разобрана: слишком длинная, знаков: {len(line)}"
    bad = f"строка не разобрана, знаков: {len(line)}; она есть в логе попытки"
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return {}, [], bad
    if not isinstance(data, dict):
        return {}, [], bad
    role, message = data.get("type"), data.get("message")
    if role not in ("assistant", "user"):
        return data, [], None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return data, [], None if role == "user" and isinstance(content, str) else bad
    events: list[AttemptEventIn] = []
    problem = None
    for block in content:
        try:
            event = _event(block, role, root)
        except (ValueError, TypeError, RecursionError):
            problem = bad
            continue
        if event is None:
            continue
        if len(events) == LINE_MAX_EVENTS:
            return data, events, f"в одной строке больше {LINE_MAX_EVENTS} действий, остальные не записаны"
        events.append(event)
    return data, events, problem


def parse_events(line: str, root: str | None = None) -> list[AttemptEventIn]:
    """Actions in one stdout line; anything else, malformed lines included, gives [].

    `root` is the repository path as the agent sees it. A tool result carries only the id of its call:
    `EventParser` also fills in the tool and the file, and leaves a note where a line could not be read.
    """
    return _parse(line, root)[1]


class EventParser:
    """One agent run: learns the repository path from the init line and links results to their calls."""

    def __init__(self, root: str | None = None) -> None:
        self._root = root
        self._calls: dict[str, tuple[str | None, str | None]] = {}  # not answered yet, oldest first

    def feed(self, line: str) -> list[AttemptEventIn]:
        data, events, problem = _parse(line, self._root)
        if self._root is None and data.get("type") == "system" and data.get("subtype") == "init":
            self._root = _str(data.get("cwd"))
        for e in events:
            if e.tool_use_id is None:
                continue
            if e.kind == EventKind.tool_use:
                self._calls[e.tool_use_id] = (e.tool, e.file)
                if len(self._calls) > OPEN_CALLS_MAX:
                    del self._calls[next(iter(self._calls))]
            elif e.kind == EventKind.tool_result:
                e.tool, e.file = self._calls.pop(e.tool_use_id, (None, None))
        return events if problem is None else [*events, service_note(problem)]
