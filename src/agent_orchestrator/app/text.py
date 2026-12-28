"""Russian wording and safe handling of agent text. No Qt here."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from agent_orchestrator.models import (
    AttemptStatus, AttributionKind, ErrorReport, EventKind, FindingStatus, HistoryKind, Outcome, Role, Severity, Step,
    TaskState, utcnow,
)

LINE_MAX = 2000  # longer lines are split on screen: laying one out would freeze the window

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

# C0/C1 controls except tab and newline, line/paragraph separators, zero-width and bidi characters: they can hide or
# reorder what the reader sees, so they are shown instead of obeyed.
_HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff\ufff9-\ufffb]")
_COLOUR = re.compile("\x1b\\[[0-9;]*m")


def _show(match: re.Match[str]) -> str:
    code = ord(match.group())
    return chr(0x2400 + code) if code < 0x20 else f"‹U+{code:04X}›"


def clean(text: str) -> str:
    """Multi-line text as it is safe to read: invisible characters become visible."""
    return _HIDDEN.sub(_show, text.replace("\r\n", "\n"))


def one_line(text: str, limit: int = 300) -> str:
    text = " ".join(text[: limit * 4].split())
    return clean(text if len(text) <= limit else text[: limit - 1] + "…")


def log_text(text: str) -> str:
    """Terminal colours are noise in a log; every other control character is shown."""
    return clean(_COLOUR.sub("", text))


def split_long(line: str) -> list[str]:
    """Nothing is dropped: the rest of an overlong line continues below, marked with an arrow."""
    if len(line) <= LINE_MAX:
        return [line]
    parts = [line[i:i + LINE_MAX] for i in range(0, len(line), LINE_MAX)]
    return [parts[0], *("↳ " + x for x in parts[1:])]


def payload_text(payload: str) -> str:
    """Tool input is a JSON object: show its fields with real line breaks."""
    try:
        data = json.loads(payload)
    except ValueError:
        return payload
    if not isinstance(data, dict) or not data:
        return payload
    out = []
    for key, value in data.items():
        value = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        out.append(f"{key}:\n{value}" if "\n" in value else f"{key}: {value}")
    return "\n".join(out)


def safe_pr_url(url: str | None) -> str | None:
    """`url` if it is an https link to github.com itself, else None."""
    if not url or not re.fullmatch(r"https://github\.com/[A-Za-z0-9._~%/#?=&+-]*", url):
        return None  # an allowlist of characters: no userinfo, port, backslash, whitespace or control character
    parts = urlsplit(url)
    return url if parts.scheme == "https" and parts.netloc == "github.com" else None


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
    return one_line(f"{file}:{line}" if line is not None else file)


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
