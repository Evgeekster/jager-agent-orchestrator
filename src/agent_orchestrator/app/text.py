"""Russian wording and safe handling of agent text. No Qt here."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from agent_orchestrator.models import (
    AttemptStatus, AttributionKind, CommitFile, ErrorReport, EventKind, FindingStatus, HistoryKind, Outcome, Role, Severity, Step,
    TaskState, utcnow,
)
from agent_orchestrator.textsafe import plain

LINE_MAX = 2000  # longer lines are split on screen: laying one out would freeze the window
MORE = "↳ "  # begins the rest of a split line

STATE = {
    TaskState.QUEUED: "в очереди", TaskState.HUMAN: "PR ждёт вас", TaskState.BLOCKED: "заблокирована",
}  # the other states are pipeline steps and keep their names
STEP_HINT = {
    Step.TESTS: "агент пишет тесты", Step.DEV: "агент пишет код", Step.CHECKS: "проверки проекта",
    Step.REVIEW: "агент проверяет код", Step.SECURITY: "агент проверяет безопасность", Step.QA: "приёмка",
    Step.PUBLISH: "отправка ветки и PR",
}
SEVERITY = {
    Severity.critical: "критично", Severity.high: "важно", Severity.medium: "средне", Severity.low: "мелочь",
}
FINDING_STATUS = {
    FindingStatus.open: "открыто", FindingStatus.fixed: "исправлено", FindingStatus.reported: "указано в PR",
}
HISTORY_KIND = {
    HistoryKind.commit: "Коммит", HistoryKind.finding: "Замечание", HistoryKind.crash: "Сбой",
}
EVENT_KIND = {EventKind.text: "Текст", EventKind.tool_use: "Вызов", EventKind.tool_result: "Результат"}
ROLE = {
    Role.planner: "планировщик", Role.tester: "тестировщик", Role.dev: "разработчик", Role.reviewer: "ревьюер",
    Role.security: "безопасность", Role.qa: "приёмка",
}
NOT_RECORDED = "Не записано"
NO_CULPRIT = "виновник не установлен"

NO_TITLE = "(без названия)"

_COLOUR = re.compile("\x1b\\[[0-9;]*m")
_GAP = re.compile("[ \t\n]+")
FULL_MAX = 4000  # a tooltip


def clean(text: str) -> str:
    """Multi-line text as it is safe to read: invisible characters become visible."""
    return plain(text.replace("\r\n", "\n"))


def one_line(text: str, limit: int = 300) -> str:
    """The text on one line; whatever did not fit is marked with an ellipsis."""
    text = text.lstrip(" \t\r\n")
    shown = _GAP.sub(" ", clean(text[: limit * 4])).rstrip(" ")
    if len(shown) > limit or text[limit * 4:].strip(" \t\r\n"):
        return shown[: limit - 1].rstrip(" ") + "…"
    return shown


def title(text: str, limit: int = 300) -> str:
    """`one_line` for a heading, which must not be blank."""
    return one_line(text, limit) or NO_TITLE


def path(text: str, limit: int = 300) -> str:
    """A file name exactly as it is, spaces included; a byte that was not text is an escape. A long one loses its middle: the end matters most."""
    shown = clean(text).replace("\n", "<U+000A>").replace("\t", "<U+0009>").replace("\ufffd", "<U+FFFD>")
    if len(shown) <= limit:
        return shown
    half = (limit - 1) // 2
    return shown[:half] + "…" + shown[-half:]


def full(text: str) -> str:
    """For tooltips: the text a row had to shorten."""
    shown = clean(text[:FULL_MAX])
    return shown + "\n… показано начало" if len(text) > FULL_MAX else shown


def log_text(text: str) -> str:
    """Terminal colours are noise in a log; every other control character is shown."""
    return clean(_COLOUR.sub("", text))


def split_long(line: str) -> list[str]:
    """Nothing is dropped: the rest of an overlong line continues below, marked with an arrow."""
    if len(line) <= LINE_MAX:
        return [line]
    parts = [line[i:i + LINE_MAX] for i in range(0, len(line), LINE_MAX)]
    return [parts[0], *(MORE + x for x in parts[1:])]


# ---- diffs ----

_RTL = re.compile("[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc\U00010800-\U00010fff\U0001e800-\U0001efff]")
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)" "((?:[^"\\]|\\.)*)"')
_ESCAPED = re.compile(rb"\\([0-7]{3}|.)")
_LETTERS = dict(zip(b"abfnrtv", b"\a\b\f\n\r\t\v"))


def has_rtl(line: str) -> bool:
    """Letters written from right to left also move the signs around them, so code may read differently than it runs."""
    return _RTL.search(line) is not None


def _unquote(name: str) -> str:
    """A path as git quotes it: C escapes and octal bytes. Bytes that are no text stay escapes, or two names could merge."""
    def byte(m: re.Match[bytes]) -> bytes:
        return bytes([int(m[1], 8) & 0xFF if len(m[1]) == 3 else _LETTERS.get(m[1][0], m[1][0])])

    return _ESCAPED.sub(byte, name.encode()).decode(errors="backslashreplace")


@dataclass
class FileDiff:
    """The section of one file in a diff."""

    path: str | None  # None: the header does not say it clearly
    row: int  # where it starts
    added: int = 0
    deleted: int = 0


PARTLY = "показан не полностью"
ABSENT = "раздела нет"


def _count(sums: dict[Any, list[int]], name: str | None, added: int, deleted: int) -> None:
    row = sums.setdefault(name, [0, 0, 0])
    row[0], row[1], row[2] = row[0] + 1, row[1] + added, row[2] + deleted


def unshown(files: Sequence[CommitFile], omitted: int, sections: Sequence[FileDiff],
            truncated: bool) -> tuple[dict[str, str], int]:
    """Files of a commit whose changes its diff does not show, each with the reason, and how many more without a name.

    The line counts of the commit are git's own; the diff has been through masking and truncation since.
    """
    wanted: dict[str, list[int]] = {}  # name -> how many files, lines added, lines deleted
    found: dict[str | None, list[int]] = {}
    for f in files:
        _count(wanted, f.path, f.added or 0, f.deleted or 0)
    for x in sections:
        _count(found, x.path, x.added, x.deleted)
    last = sections[-1].path if truncated and sections else None
    out = {}
    for name, sums in wanted.items():
        there = found.pop(name, [0, 0, 0])
        if there[0] < sums[0]:
            out[name] = ABSENT
        elif there != sums or name == last:
            out[name] = PARTLY
    unnamed = sum(sums[0] for sums in found.values())
    return out, max(omitted - unnamed, 0)


class DiffReader:
    """Tells, line by line, what each line of a `git diff` is.

    Every line of a file's content begins with a sign inside a hunk, so a line that begins with `diff --git` is always
    a real header and whatever begins with + or - after the first @@ is content, `+++x` included. The numbers in @@ are
    not used: hiding a multi-line secret joins lines, and a count that is off would take the next header for content.
    """

    def __init__(self) -> None:
        self._inside = False
        self._header = False
        self.starts = False  # the line just read begins the section of a file, `file` if its name is clear
        self.file: str | None = None

    def read(self, line: str) -> str:
        """The sign of a content line (' ' for context), '@' for a hunk header, '=' for the header of a file, else ''."""
        self.starts, self.file = False, None
        first = line[:1]
        if first == "@":
            self._inside, self._header = True, False
            return "@"
        if self._inside and first in ("+", "-", " "):
            return first
        if line.startswith("diff --git "):
            self._inside, self._header, self.starts = False, True, True
            self.file = self._name(line.removeprefix("diff --git "))
        return "=" if self._header and line else ""

    @staticmethod
    def _name(both: str) -> str | None:
        """Both names are the same, as renames are not detected; anything else is not guessed at."""
        if (quoted := _QUOTED.fullmatch(both)) is not None:
            old, new = _unquote(quoted[1]), _unquote(quoted[2])
        else:
            half = len(both) // 2
            old, new = both[:half], both[half + 1:]
        same = old.startswith("a/") and new.startswith("b/") and old[2:] == new[2:]
        return new[2:] if same else None


# ---- tool input ----

def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a repeated key would hide the first value")
    return found


def _indented(value: object, limit: int) -> str:
    """Pretty JSON, given up once it grows out of proportion: every level of nesting indents every line in it."""
    out, size = [], 0
    for piece in json.JSONEncoder(ensure_ascii=False, indent=2).iterencode(value):
        out.append(piece)
        size += len(piece)
        if size > limit:
            raise ValueError("too deep to be readable")
    return "".join(out)


def payload_text(payload: str) -> str:
    """Tool input is a JSON object: show its fields with real line breaks, or the payload as it is.

    Lines of a value are indented, so that text inside a value cannot pass for another field.
    """
    limit = 4 * len(payload) + 1000
    try:
        data = json.loads(payload, object_pairs_hook=_unique)
        if not isinstance(data, dict) or not data:
            return payload
        out = []
        for key, value in data.items():
            name = key if key.isprintable() else json.dumps(key)
            value = value if isinstance(value, str) else _indented(value, limit)
            out.append(f"{name}:\n{indent(value)}" if "\n" in value else f"{name}: {value}")
    except (ValueError, RecursionError):
        return payload
    return "\n".join(out)


def indent(text: str) -> str:
    return "\n".join("    " + line for line in text.split("\n"))


_PR = re.compile(r"https://github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/[0-9]+")


def safe_pr_url(url: str | None, repo: str | None = None) -> str | None:
    """`url` if it is exactly the address of a pull request on github.com, in `repo` when that is given."""
    found = _PR.fullmatch(url or "")
    if found is None or any(part.strip(".") == "" for part in found[1].split("/")):
        return None
    if repo is not None and found[1].lower() != repo.lower():
        return None  # GitHub ignores the case of owner and name
    return url


# ---- time, money, places ----

def when(ts: datetime) -> str:
    local = ts.astimezone()
    today = utcnow().astimezone().date()
    if local.date() == today:
        return f"{local:%H:%M}"
    return f"{local:%d.%m %H:%M}" if local.year == today.year else f"{local:%d.%m.%Y %H:%M}"


def clock(ts: datetime) -> str:
    return f"{ts.astimezone():%H:%M:%S}"


def lasted(delta: timedelta) -> str:
    seconds = max(int(delta.total_seconds()), 0)
    if seconds < 60:
        return f"{seconds} с"
    if seconds < 3600:
        return f"{seconds // 60} мин"
    return f"{seconds // 3600} ч {seconds % 3600 // 60:02d} мин"


def plural(n: int, one: str, few: str, many: str) -> str:
    tail = n % 100
    word = many if 11 <= tail <= 14 else one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many
    return f"{n} {word}"


def money(usd: float) -> str:
    return f"${usd:.2f}"


def place(file: str | None, line: int | None) -> str:
    if not file:
        return ""
    return path(file) + (f":{line}" if line is not None else "")


def attempt_name(step: Step, number: int) -> str:
    return f"{step.value} №{number}"


def attempt_result(status: AttemptStatus, outcome: Outcome | None) -> tuple[str, str, str]:
    """(glyph, text, tone)"""
    if status == AttemptStatus.running:
        return "●", "идёт", "info"
    if status == AttemptStatus.interrupted:
        return "‖", "прервана", "neutral"
    return {
        Outcome.ok: ("✓", "готово", "ok"), Outcome.fail: ("↩", "есть замечания", "danger"),
        Outcome.crash: ("✕", "сбой", "warn"), None: ("?", "итог неизвестен", "neutral"),
    }[outcome]


def culprit(e: ErrorReport) -> str:
    """Who introduced the error, in one line. Nobody is blamed without proof by `git blame`."""
    sha = (e.introduced_commit or "")[:7]
    if e.attribution == AttributionKind.preexisting:
        return "Строка существовала до задачи"
    if e.attribution == AttributionKind.checked_commit:
        return f"Проверенный коммит {sha}, {NO_CULPRIT}"
    if e.attribution != AttributionKind.blame:
        return NO_CULPRIT.capitalize()
    parts = ["Внёс: " + one_line(e.introduced_agent_name or "агент не записан"), sha]
    if e.introduced_step is not None and e.introduced_attempt_number is not None:
        parts.append(attempt_name(e.introduced_step, e.introduced_attempt_number))
    if e.introduced_agent_model:
        parts.append(one_line(e.introduced_agent_model))
    return " · ".join(x for x in parts if x)
