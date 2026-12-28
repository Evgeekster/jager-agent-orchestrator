"""Agent actions out of `claude --output-format stream-json`: what was said, called and returned."""

from __future__ import annotations

import json
import posixpath
from typing import Any

from agent_orchestrator.models import AttemptEventIn, EventKind

# The tools that name the file they touch. Bash does not: its edits have no file in the history.
_FILE_KEY = {
    "Read": "file_path", "Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
}
PATH_MAX = 4096


def _clean(text: str) -> str:
    """JSON may carry lone surrogates, which neither SQLite nor the socket can encode."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _str(value: Any) -> str | None:
    return _clean(value) if isinstance(value, str) else None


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
        tool, tool_input = _str(block.get("name")), block.get("input")
        path = tool_input.get(_FILE_KEY.get(tool or "", "")) if isinstance(tool_input, dict) else None
        return AttemptEventIn(kind=EventKind.tool_use, tool=tool, file=repo_path(path, root),
                              tool_use_id=_str(block.get("id")), payload=_json(tool_input))
    if role == "user" and kind == "tool_result":
        return AttemptEventIn(kind=EventKind.tool_result, tool_use_id=_str(block.get("tool_use_id")),
                              payload=_result_text(block.get("content")))
    return None


def _load(line: str) -> dict:
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _parse(data: dict, root: str | None) -> list[AttemptEventIn]:
    role, message = data.get("type"), data.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if role not in ("assistant", "user") or not isinstance(content, list):
        return []
    events = []
    for block in content:
        try:
            event = _event(block, role, root)
        except (ValueError, TypeError, RecursionError):
            continue
        if event is not None:
            events.append(event)
    return events


def parse_events(line: str, root: str | None = None) -> list[AttemptEventIn]:
    """Actions in one stdout line; anything else, malformed lines included, gives [].

    `root` is the repository path as the agent sees it. A tool result carries only the id of its call:
    `EventParser` also fills in the tool and the file.
    """
    return _parse(_load(line), root)


class EventParser:
    """One agent run: learns the repository path from the init line and links results to their calls."""

    def __init__(self, root: str | None = None) -> None:
        self._root = root
        self._calls: dict[str, tuple[str | None, str | None]] = {}

    def feed(self, line: str) -> list[AttemptEventIn]:
        data = _load(line)
        if self._root is None and data.get("type") == "system" and data.get("subtype") == "init":
            self._root = _str(data.get("cwd"))
        events = _parse(data, self._root)
        for e in events:
            if e.tool_use_id is None:
                continue
            if e.kind == EventKind.tool_use:
                self._calls[e.tool_use_id] = (e.tool, e.file)
            elif e.kind == EventKind.tool_result:
                e.tool, e.file = self._calls.pop(e.tool_use_id, (None, None))
        return events
