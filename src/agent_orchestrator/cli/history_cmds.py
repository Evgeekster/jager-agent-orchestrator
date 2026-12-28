"""`ao history`, `ao commit show`, `ao errors show`: what happened, and what led to an error."""

from __future__ import annotations

import argparse
import re
import shlex
import unicodedata
from datetime import datetime
from typing import Any

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import ApiClient
from agent_orchestrator.cli.common import CliError, call_service, emit, indent, table
from agent_orchestrator.history import SERVICE, resolve_file
from agent_orchestrator.models import HistoryKind

NOT_RECORDED = "не записано"
KIND_TEXT = {"commit": "коммит", "finding": "замечание", "crash": "сбой"}
EVENT_TEXT = {"text": "текст", "tool_use": "вызов", "tool_result": "результат"}
NO_CULPRIT = {
    "checked_commit": "проверенный коммит, виновник не установлен",
    "preexisting": "существовало до задачи",
    "unknown": "виновник не установлен",
}
BASH_NOTE = ("Здесь видны только действия, назвавшие файл его обычным путём: правки через Bash, по ссылке или через /proc "
             "сюда не попадают.")
PAYLOAD_PREVIEW = 2000


def _hidden(char: str) -> bool:
    """Controls, reordering marks, and characters that look like nothing or like a space."""
    code = ord(char)
    return char not in "\t\n" and (
        unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") or char in "\u115f\u1160\u2800\u3164\uffa0"
        or char in "\u180b\u180c\u180d\u180f" or 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF
    )


class _Visible(dict):
    """str.translate table: hidden characters become `<U+XXXX>`, the rest stays."""

    def __missing__(self, code: int) -> str:
        char = chr(code)
        self[code] = f"<U+{code:04X}>" if _hidden(char) else char
        return self[code]


_VISIBLE = _Visible()
_EMOJI_GLUE = re.compile("[\ufe0f\u200d]")


def _is_symbol(char: str) -> bool:
    return char in "\u203c\u2049\u3030" or (unicodedata.category(char) in ("So", "Sm") and not _hidden(char))


def _inside_emoji(text: str, i: int) -> bool:
    """Is the colour selector or the joiner at `i` a part of an emoji, as in a warning sign or a person at a laptop?"""
    before, after = text[i - 1:i] if i else "", text[i + 1:i + 2]
    if not before:
        return False
    if text[i] == "\ufe0f":
        return _is_symbol(before) or (before in "0123456789#*" and after == "\u20e3")
    skin_tone = "\U0001f3fb" <= before <= "\U0001f3ff"
    joinable = _is_symbol(before) or skin_tone or (before == "\ufe0f" and _inside_emoji(text, i - 1))
    return joinable and bool(after) and _is_symbol(after)


def plain(text: str) -> str:
    """Agent-made text that can neither drive the terminal nor hide or reorder a part of itself."""
    out, start = [], 0
    for m in _EMOJI_GLUE.finditer(text):
        if _inside_emoji(text, m.start()):
            out += [text[start:m.start()].translate(_VISIBLE), m[0]]
            start = m.end()
    return "".join([*out, text[start:].translate(_VISIBLE)])


def _block(text: str, prefix: str = "    ") -> str:
    """Multi-line agent text. Everything in it is indented, so lines of the service itself start further left."""
    return indent(plain(text), prefix)  # plain first: `indent` would break lines at some of the hidden characters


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
    return ["", f"{title}:", _block(body)] if body else ["", f"{title}: {NOT_RECORDED}"]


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
    omitted = f" (ещё {c['files_omitted']} не показаны)" if c["files_omitted"] else ""
    out = [
        f"Коммит: {_line(c['sha'])}", f"Родитель: {_line(c['parent'])}", f"Заголовок: {_line(c['subject'])}",
        f"Агент: {_line(c['agent_name'])}, задача #{c['task_id']}, попытка #{c['attempt_id']}, {_time(c['created_at'])}",
        f"Файлы{omitted}:",
    ]
    for f in c["files"]:
        stat = "двоичный" if f["added"] is None else f"+{f['added']} -{f['deleted']}"
        out.append(f"  {_line(f['path'])}  {stat}")
    return out


def _diff_lines(c: dict) -> list[str]:
    cut = " (обрезан, сохранены первые 2 МБ)" if c["diff_truncated"] else ""
    return ["", f"Diff{cut}:", c["diff"].rstrip("\n")]


def render_commit(c: dict) -> str:
    return "\n".join([*_commit_lines(c), *_diff_lines(c)])


def render_events(events: list[dict], preview: int | None = None) -> str:
    out = []
    for e in events:
        if e["kind"] == "text" and e["tool"] == SERVICE:
            out.append(f"[{_line(e['payload'])}]")
            continue
        head = [f"[{e['seq']}]", _time(e["ts"]), EVENT_TEXT[e["kind"]], *(_line(e[k]) for k in ("tool", "file") if e[k])]
        payload = e["payload"]
        shortened = preview is not None and len(payload) > preview
        out += [" ".join(head), _block(payload[:preview] if shortened else payload)]
        if shortened:
            out.append("[показано начало, целиком: --events]")
        elif e["truncated"]:
            out.append("[обрезано при записи]")
    return "\n".join(out)


def _file_actions(ctx: dict, more: bool) -> list[str]:
    e, commit, shown = ctx["error"], ctx["commit"], ctx["file_events"]
    everything = f"Все действия попытки: ao errors show {e['finding_id']} --events"
    incomplete = ["Действия этой попытки записаны не полностью."] if ctx["events_incomplete"] else []
    if not e["file"]:
        return ["", *incomplete, f"Замечание не называет файл. {everything}"]
    out = ["", *incomplete]
    if commit:
        changed, complete = [f["path"] for f in commit["files"]], not commit["files_omitted"]
        name = resolve_file(e["file"], changed, e["task_id"], complete=complete)
        note = None
        if complete and name not in changed:
            note = ("Имя файла в замечании не совпало с файлами попытки: файл могли переименовать."
                    if e["attribution"] == "blame" else "Коммит не менял этот файл.")
        elif name is None:
            note = "Файл из замечания не удалось сопоставить: список файлов коммита неполон."
        if note:
            out.append(note)
            if not shown:
                return [*out, everything]
    if shown:
        out += ["Действия с этим файлом:", indent(render_events(shown, PAYLOAD_PREVIEW), "  ")]
        if more:
            out.append(f"Показаны первые {len(shown)}.")
    elif more:
        out.append("Действия с этим файлом есть, но не поместились в ответ.")
    else:
        out.append("Действия с этим файлом: не найдены.")
    return [*out, f"{BASH_NOTE} {everything}"]


def render_error(ctx: dict, events: list[dict] | None, more: bool = False) -> str:
    """`events`: every action of the attempt that introduced the error, or None to show the ones with its file.
    `more`: there are more actions with the file than the context holds."""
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
    if commit:
        out += ["", *_commit_lines(commit)]
    elif e["introduced_commit"]:  # found before commits were recorded
        out += ["", f"Коммит: {_line(e['introduced_commit'])}"]
        out += [f"Заголовок: {_line(e['commit_subject'])}"] if e["commit_subject"] else []
        out.append("diff не записан")
    else:
        out += ["", f"Коммит: {NOT_RECORDED}"]
    if dev is not None:
        out += _section("Промпт", dev["prompt"])
        if dev["input_findings"] or dev["input_findings_omitted"]:
            out += ["", "Замечания на входе:"]
            out += [f"  #{f['finding_id']} [{f['severity']}] {_line(f['title'])}" for f in dev["input_findings"]]
            if dev["input_findings_omitted"]:
                out.append(f"(ещё замечаний: {dev['input_findings_omitted']})")
        if not ctx["events_recorded"]:
            out += _section("Действия агента", None)
        elif events is not None:
            out += ["", "Все действия попытки:", indent(render_events(events), "  ")]
        else:
            out += _file_actions(ctx, more)
    if commit:
        out += _diff_lines(commit)
    return "\n".join(out)


# --- commands ----------------------------------------------------------------


async def _project_id(client: ApiClient, ref: str) -> int:
    if ref.isdecimal():
        return int(ref)
    for x in (await client.call(p.PROJECT_LIST))["projects"]:
        if x["name"] == ref:
            return x["id"]
    raise CliError(f"проект {ref!r} не найден; если он в архиве, укажите его id: --project ID")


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
    events, more = None, False
    if args.events:
        events = await _all_events(client, r["introduced_by"]["id"]) if r["introduced_by"] else []
        r["events"] = events
    elif r["introduced_by"] and r["error"]["file"] and not args.json:
        seen = r["file_events"][-1]["seq"] + 1 if r["file_events"] else 0
        rest = await client.call(p.ATTEMPT_EVENTS, attempt_id=r["introduced_by"]["id"], file=r["error"]["file"],
                                 from_seq=seen, limit=1)
        more = bool(rest["events"])
    _show(args, r, render_error(r, events, more))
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
