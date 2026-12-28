"""`ao history`, `ao commit show`, `ao errors show`: what happened, and what led to an error."""

from __future__ import annotations

import argparse
import re
import shlex
from datetime import datetime
from typing import Any

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import ApiClient
from agent_orchestrator.cli.common import CliError, call_service, emit, indent, table
from agent_orchestrator.models import HistoryKind

NOT_RECORDED = "не записано"
KIND_TEXT = {"commit": "коммит", "finding": "замечание", "crash": "сбой"}
EVENT_TEXT = {"text": "текст", "tool_use": "вызов", "tool_result": "результат"}
NO_CULPRIT = {
    "checked_commit": "проверенный коммит, виновник не установлен",
    "preexisting": "существовало до задачи",
    "unknown": "виновник не установлен",
}
BASH_NOTE = "Правки через Bash не называют файл и здесь не видны."
PAYLOAD_PREVIEW = 2000

_CSI = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")  # colours, cursor movement
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # all but tab and newline
_BIDI = re.compile(r"[\u202a-\u202e\u2066-\u2069]")


def plain(text: str) -> str:
    """Agent-made text that cannot drive the terminal or show itself in another order than it is written."""
    return _BIDI.sub(lambda m: f"<U+{ord(m[0]):04X}>", _CONTROL.sub("", _CSI.sub("", text)))


def _show(args: argparse.Namespace, result: Any, text: str) -> None:
    """The only way out of this module: nothing is printed without `plain`."""
    emit(args, result, plain(text))


def _line(value: Any) -> str:
    """One table cell or header field: a newline in it could fake a row."""
    return " ".join(plain(str(value)).split())


def _time(ts: str) -> str:
    return datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _where(row: dict) -> str | None:
    if not row["file"]:
        return None
    return _line(row["file"]) + (f":{row['line']}" if row["line"] is not None else "")


def _attempt(a: dict) -> str:
    snap = a.get("agent_snapshot")
    who = f", агент {snap['name']} ({snap['role']}, {snap['model']})" if snap else ""
    return _line(f"{a['step']}#{a['number']} (попытка #{a['id']}){who}")


def _section(title: str, body: str | None) -> list[str]:
    return ["", f"{title}:", indent(body)] if body else ["", f"{title}: {NOT_RECORDED}"]


# --- rendering ---------------------------------------------------------------


def render_history(items: list[dict]) -> str:
    if not items:
        return "История пуста."
    rows = []
    for i in items:
        ref = i["ref"][:10] if i["kind"] == "commit" else i["ref"]
        kind = KIND_TEXT[i["kind"]] + (" (безопасность)" if i["security"] else "")
        cells = [_time(i["ts"]), kind, ref, f"#{i['task_id']}", i["step"], i["agent_name"], i["severity"], _where(i),
                 i["title"]]
        rows.append([None if c is None else _line(c) for c in cells])
    return table(["ВРЕМЯ", "ВИД", "ID", "ЗАДАЧА", "ШАГ", "АГЕНТ", "ВАЖНОСТЬ", "МЕСТО", "ЗАГОЛОВОК"], rows)


def _commit_lines(c: dict) -> list[str]:
    out = [
        f"Коммит: {_line(c['sha'])}", f"Родитель: {_line(c['parent'])}", f"Заголовок: {_line(c['subject'])}",
        f"Агент: {_line(c['agent_name'])}, задача #{c['task_id']}, попытка #{c['attempt_id']}, {_time(c['created_at'])}",
        "Файлы:",
    ]
    for f in c["files"]:
        stat = "двоичный" if f["added"] is None else f"+{f['added']} -{f['deleted']}"
        out.append(f"  {_line(f['path'])}" + ("" if f["path"].startswith("… ") else f"  {stat}"))
    return out


def _diff_text(c: dict) -> str:
    return c["diff"].rstrip("\n") + ("\n[diff обрезан: сохранены первые 2 МБ]" if c["diff_truncated"] else "")


def render_commit(c: dict) -> str:
    return "\n".join([*_commit_lines(c), "", _diff_text(c)])


def render_events(events: list[dict], preview: int | None = None) -> str:
    out = []
    for e in events:
        head = [f"[{e['seq']}]", _time(e["ts"]), EVENT_TEXT[e["kind"]], *(_line(e[k]) for k in ("tool", "file") if e[k])]
        payload = e["payload"]
        if preview is not None and len(payload) > preview:
            payload = payload[:preview] + "\n[показано начало, целиком: --events]"
        elif e["truncated"]:
            payload += "\n[обрезано при записи]"
        out += [" ".join(head), indent(payload)]
    return "\n".join(out)


def render_error(ctx: dict, events: list[dict] | None) -> str:
    """`events`: every action of the attempt that introduced the error, or None to show the ones with its file."""
    e, dev, commit = ctx["error"], ctx["introduced_by"], ctx["commit"]
    category = f", категория {_line(e['category'])}" if e["category"] else ""
    out = [
        f"Ошибка #{e['finding_id']} [{e['severity']}{category}]: {_line(e['title'])}",
        f"Задача #{e['task_id']}: {_line(e['task_title'])}",
        f"Место: {_where(e) or 'не указано'}   Статус: {e['status']}",
        f"Нашёл: {_attempt(ctx['found_by'])}",
        *_section("Сценарий", e["scenario"]),
    ]
    if e["snippet"]:
        out += _section("Код", e["snippet"])
    if e["detail"]:
        out += _section("Детали", e["detail"])
    proven = e["attribution"] == "blame"
    if not proven:
        out += ["", f"Кто внёс: {NO_CULPRIT[e['attribution']]}"]
    if e["attribution"] not in ("blame", "checked_commit"):
        return "\n".join(out)

    if dev is not None:
        out += ["" if proven else "Проверенная попытка:", f"{'Внёс: ' if proven else '  '}{_attempt(dev)}"]
    out += ["", *(_commit_lines(commit) if commit else [f"Коммит: {NOT_RECORDED}"])]
    if dev is not None:
        out += _section("Промпт", dev["prompt"])
        if dev["input_findings"]:
            out += ["", "Замечания на входе:"]
            out += [f"  #{f['finding_id']} [{f['severity']}] {_line(f['title'])}" for f in dev["input_findings"]]
        if not ctx["events_recorded"]:
            out += _section("Действия агента", None)
        elif events is not None:
            out += _section("Все действия попытки", render_events(events))
        else:
            shown = render_events(ctx["file_events"], PAYLOAD_PREVIEW) or "нет"
            out += ["", "Действия с этим файлом:", indent(shown, "  "),
                    f"  {BASH_NOTE} Все действия попытки: ao errors show {e['finding_id']} --events"]
            if len(ctx["file_events"]) >= p.ERROR_CONTEXT_MAX_EVENTS:
                out.append(f"  Показаны первые {p.ERROR_CONTEXT_MAX_EVENTS}.")
    if commit:
        out += ["", "Diff:", _diff_text(commit)]
    return "\n".join(out)


# --- commands ----------------------------------------------------------------


async def _project_id(client: ApiClient, ref: str) -> int:
    if ref.isdecimal():
        return int(ref)
    for x in (await client.call(p.PROJECT_LIST))["projects"]:
        if x["name"] == ref:
            return x["id"]
    raise CliError(f"проект {ref!r} не найден")


def _next_page(args: argparse.Namespace, cursor: str) -> str:
    argv = ["ao", "history"]
    for name in ("project", "task", "agent", "kind", "limit"):
        if (value := getattr(args, name)) is not None:
            argv += [f"--{name}", str(value)]
    if args.security is not None:
        argv.append("--security" if args.security else "--no-security")
    return shlex.join([*argv, "--cursor", cursor])


async def _history(client: ApiClient, args: argparse.Namespace) -> int:
    r = await client.call(
        p.HISTORY_LIST, project_id=await _project_id(client, args.project) if args.project else None,
        task_id=args.task, agent=args.agent, kind=args.kind, security=args.security, cursor=args.cursor,
        limit=args.limit,
    )
    text = render_history(r["items"])
    if r["next_cursor"]:
        text += f"\n\nДальше: {_next_page(args, r['next_cursor'])}"
    _show(args, r, text)
    return 0


async def _commit_show(client: ApiClient, args: argparse.Namespace) -> int:
    r = await client.call(p.COMMIT_GET, sha=args.sha.lower())
    _show(args, r, render_commit(r))
    return 0


async def _all_events(client: ApiClient, attempt_id: int) -> list[dict]:
    events: list[dict] = []
    seq = 0
    while True:
        page = await client.call(p.ATTEMPT_EVENTS, attempt_id=attempt_id, from_seq=seq, limit=p.EVENTS_READ_MAX_LIMIT)
        if not page["events"]:
            return events
        events += page["events"]
        seq = page["next_seq"]


async def _errors_show(client: ApiClient, args: argparse.Namespace) -> int:
    r = await client.call(p.ERROR_CONTEXT, finding_id=args.id)
    events = None
    if args.events:
        events = await _all_events(client, r["introduced_by"]["id"]) if r["introduced_by"] else []
        r["events"] = events
    _show(args, r, render_error(r, events))
    return 0


def _command(parser: argparse.ArgumentParser, body: Any) -> None:
    parser.set_defaults(handler=lambda args: call_service(args, lambda client: body(client, args)))


def register(subparsers: argparse._SubParsersAction) -> None:
    hist = subparsers.add_parser("history", help="commits, findings and crashes, newest first")
    hist.add_argument("--project", help="project name or id")
    hist.add_argument("--task", type=int)
    hist.add_argument("--agent", help="who wrote the commit, introduced the error or crashed")
    hist.add_argument("--kind", choices=[k.value for k in HistoryKind])
    hist.add_argument("--security", action=argparse.BooleanOptionalAction, help="only (or no) security findings")
    hist.add_argument("--limit", type=int, default=p.HISTORY_DEFAULT_LIMIT, help=f"at most {p.HISTORY_MAX_LIMIT}")
    hist.add_argument("--cursor", help="next page, as printed by the previous one")
    _command(hist, _history)

    commit = subparsers.add_parser("commit", help="commits made by agents").add_subparsers(dest="sub", required=True)
    show = commit.add_parser("show", help="files and diff")
    show.add_argument("sha", help="full or at least 7 digits")
    _command(show, _commit_show)

    errors = subparsers.add_parser("errors", help="errors found in agents' code").add_subparsers(dest="sub", required=True)
    show = errors.add_parser("show", help="the error, its commit, and the prompt and actions behind it")
    show.add_argument("id", type=int, help="finding id, see `ao history --kind finding`")
    show.add_argument("--events", action="store_true", help="every action of the attempt, not only with this file")
    _command(show, _errors_show)
