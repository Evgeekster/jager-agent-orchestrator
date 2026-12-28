"""`ao` command line: a thin client over the service socket."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import ApiClient, ConnectionLost, ProtocolMismatch, follow_log
from agent_orchestrator.models import Config

PREEXISTING_TEXT = "существовало до задачи"
UNKNOWN_TEXT = "не определено"


class CliError(Exception):
    """User-facing failure; printed to stderr, exit code 1."""


def default_socket() -> str:
    return os.environ.get("AO_SOCKET") or str(Config.production_defaults().socket_path)


# --- rendering ---------------------------------------------------------------


def table(headers: list[str], rows: list[list[Any]]) -> str:
    cells = [[str(c) if c is not None else "-" for c in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in cells)) if cells else len(h) for i, h in enumerate(headers)]
    lines = ["  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip()]
    lines += ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in cells]
    return "\n".join(lines)


def _indent(text: str, prefix: str = "    ") -> str:
    return "\n".join(prefix + ln for ln in text.splitlines())


def render_projects(projects: list[dict]) -> str:
    return table(
        ["ID", "NAME", "REPO", "BRANCH", "STEPS", "ARCHIVED"],
        [[x["id"], x["name"], x["repo"], x["base_branch"], ",".join(x["enabled_steps"]),
          "yes" if x["archived"] else ""] for x in projects],
    )


def render_agents(agents: list[dict]) -> str:
    return table(
        ["ID", "NAME", "ROLE", "MODEL", "CLI", "ACTIVE"],
        [[a["id"], a["name"], a["role"], a["model"], a["cli"], "yes" if a["active"] else "no"] for a in agents],
    )


def render_tasks(tasks: list[dict]) -> str:
    return table(
        ["ID", "PROJECT", "STATE", "RETURNS", "COST", "TITLE"],
        [[t["id"], t["project_id"], t["state"] + (" (paused)" if t["paused"] else ""), t["returns"],
          f"${t['cost_usd']:.2f}", t["title"]] for t in tasks],
    )


def render_task_detail(d: dict) -> str:
    t = d["task"]
    out = [
        f"Task #{t['id']}: {t['title']}",
        f"State: {t['state']}{' (paused)' if t['paused'] else ''}   Returns: {t['returns']}   "
        f"Crashes: {t['crashes']}   Cost: ${t['cost_usd']:.2f}",
    ]
    for key, label in (("branch", "Branch"), ("head_commit", "Head"), ("pr_url", "PR"),
                       ("blocked_reason", "Blocked")):
        if t.get(key):
            out.append(f"{label}: {t[key]}")
    out.append("Acceptance criteria:")
    out += [f"  - {c}" for c in t["acceptance_criteria"]]
    out += ["", t["description"]]
    if d["attempts"]:
        out += ["", "Attempts:", table(
            ["ID", "STEP#N", "AGENT", "STATUS", "OUTCOME", "COMMIT", "COST"],
            [[a["id"], f"{a['step']}#{a['number']}", (a.get("agent_snapshot") or {}).get("name"),
              a["status"], a["outcome"], (a["commit_sha"] or "")[:7] or None, f"${a['cost_usd']:.2f}"]
             for a in d["attempts"]],
        )]
    if d["open_findings"]:
        out += ["", f"Open findings: {len(d['open_findings'])} (see `ao task errors {t['id']}`)"]
    return "\n".join(out)


def _attribution_cell(e: dict) -> list[Any]:
    kind = e["attribution"]
    if kind == "preexisting":
        return [PREEXISTING_TEXT, "", ""]
    if e.get("introduced_commit") is None and kind in ("unknown",):
        return [UNKNOWN_TEXT, "", ""]
    agent = f"{e.get('introduced_agent_name') or '?'} ({e.get('introduced_agent_role') or '?'}, " \
            f"{e.get('introduced_agent_model') or '?'})"
    step = (f"{e['introduced_step']}#{e['introduced_attempt_number']}"
            if e.get("introduced_step") else "-")
    return [(e["introduced_commit"] or "")[:7], agent, step]


def render_errors(errors: list[dict]) -> str:
    if not errors:
        return "Ошибок нет."
    rows = []
    for e in errors:
        commit, agent, step = _attribution_cell(e)
        where = e["file"] or "-"
        if e["file"] and e["line"] is not None:
            where = f"{e['file']}:{e['line']}"
        rows.append([commit, agent, step, where, e["severity"], e["title"]])
    out = [table(["COMMIT", "AGENT (ROLE, MODEL)", "ATTEMPT", "FILE:LINE", "SEVERITY", "TITLE"], rows)]
    for i, e in enumerate(errors, 1):
        out += ["", f"[{i}] {e['title']}", "  Сценарий:", _indent(e["scenario"])]
        if e.get("snippet"):
            out += ["  Код:", _indent(e["snippet"])]
        if e.get("detail"):
            out += ["  Детали:", _indent(e["detail"])]
    return "\n".join(out)


# --- project file ------------------------------------------------------------


def load_project_file(path: Path) -> tuple[dict, list[dict], list[dict]]:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as exc:
        raise CliError(f"cannot read {path}: {exc.strerror or exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise CliError(f"invalid TOML in {path}: {exc}") from exc
    project = data.get("project")
    if not isinstance(project, dict):
        raise CliError(f"{path}: missing [project] table")
    return project, list(data.get("checks", [])), list(data.get("agents", []))


async def save_project(client: ApiClient, path: Path) -> dict:
    project, checks, agents = load_project_file(path)
    existing = (await client.call(p.PROJECT_LIST))["projects"]
    match = next((x for x in existing if x["name"] == project.get("name")), None)
    if match is not None:
        project = {**project, "id": match["id"]}
    check_rows = [{"project_id": 0, "position": i, **c} for i, c in enumerate(checks)]
    saved = (await client.call(p.PROJECT_SAVE, project=project, checks=check_rows))["project"]
    known = {a["name"]: a["id"] for a in (await client.call(p.AGENT_LIST, project_id=saved["id"]))["agents"]}
    saved_agents = []
    for agent in agents:
        row = {**agent, "project_id": saved["id"]}
        if agent.get("name") in known:
            row["id"] = known[agent["name"]]
        saved_agents.append((await client.call(p.AGENT_SAVE, agent=row))["agent"])
    return {"project": saved, "agents": saved_agents}


# --- commands ----------------------------------------------------------------


async def run(args: argparse.Namespace) -> int:
    client = ApiClient(args.socket)
    try:
        await client.connect()
    except (FileNotFoundError, ConnectionRefusedError, PermissionError) as exc:
        raise CliError(f"служба недоступна (сокет {args.socket}): {exc.strerror or exc}") from exc
    except ProtocolMismatch as exc:
        raise CliError(str(exc)) from exc
    try:
        return await _dispatch(client, args)
    finally:
        await client.close()


def _emit(args: argparse.Namespace, result: Any, text: str) -> None:
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else text)


async def _dispatch(client: ApiClient, args: argparse.Namespace) -> int:
    cmd = args.command
    if cmd == "project":
        if args.sub == "list":
            r = await client.call(p.PROJECT_LIST)
            _emit(args, r, render_projects(r["projects"]))
        else:
            r = await save_project(client, Path(args.file))
            _emit(args, r, f"Проект {r['project']['name']} (#{r['project']['id']}) сохранён, "
                           f"агентов: {len(r['agents'])}")
    elif cmd == "agent":
        r = await client.call(p.AGENT_LIST, project_id=await _project_id(client, args.project))
        _emit(args, r, render_agents(r["agents"]))
    elif cmd == "task":
        await _task(client, args)
    elif cmd == "log":
        await _log(client, args)
    return 0


async def _project_id(client: ApiClient, ref: str) -> int:
    if ref.isdigit():
        return int(ref)
    for x in (await client.call(p.PROJECT_LIST))["projects"]:
        if x["name"] == ref:
            return x["id"]
    raise CliError(f"проект {ref!r} не найден")


async def _task(client: ApiClient, args: argparse.Namespace) -> None:
    sub = args.sub
    if sub == "list":
        params = {"state": args.state} if args.state else {}
        r = await client.call(p.TASK_LIST, **params)
        _emit(args, r, render_tasks(r["tasks"]))
    elif sub == "add":
        r = await client.call(
            p.TASK_ADD, project_id=await _project_id(client, args.project), title=args.title,
            description=args.description, acceptance_criteria=args.criterion,
        )
        _emit(args, r, f"Задача #{r['task']['id']} создана")
    elif sub == "show":
        r = await client.call(p.TASK_GET, task_id=args.id)
        _emit(args, r, render_task_detail(r))
    elif sub == "errors":
        r = await client.call(p.TASK_ERRORS, task_id=args.id)
        _emit(args, r, render_errors(r["errors"]))
    else:
        method = {"stop": p.TASK_STOP, "resume": p.TASK_RESUME, "retry": p.TASK_RETRY}[sub]
        r = await client.call(method, task_id=args.id)
        t = r["task"]
        _emit(args, r, f"Задача #{t['id']}: {t['state']}{' (paused)' if t['paused'] else ''}")


async def _log(client: ApiClient, args: argparse.Namespace) -> None:
    def show(raw: dict) -> None:
        print(json.dumps(raw, ensure_ascii=False) if args.json else f"[{raw['seq']}] {raw['text']}", flush=True)

    seq = 0
    while True:
        page = await client.call(p.LOG_READ, attempt_id=args.attempt_id, from_seq=seq)
        for line in page["lines"]:
            show(line)
        if not page["lines"]:
            break
        seq = page["next_seq"]
    if args.follow:
        await client.close()
        async for line in follow_log(args.socket, args.attempt_id, seq):
            show(line.model_dump(mode="json"))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="ao", description="Agent orchestrator CLI")
    ap.add_argument("--socket", default=default_socket(), help="service socket (default: $AO_SOCKET or production path)")
    ap.add_argument("--json", action="store_true", help="print raw JSON results")
    top = ap.add_subparsers(dest="command", required=True)

    proj = top.add_parser("project").add_subparsers(dest="sub", required=True)
    proj.add_parser("list")
    sv = proj.add_parser("save")
    sv.add_argument("file")

    ag = top.add_parser("agent").add_subparsers(dest="sub", required=True)
    al = ag.add_parser("list")
    al.add_argument("project", help="project name or id")

    task = top.add_parser("task").add_subparsers(dest="sub", required=True)
    tl = task.add_parser("list")
    tl.add_argument("--state")
    ta = task.add_parser("add")
    ta.add_argument("project", help="project name or id")
    ta.add_argument("--title", required=True)
    ta.add_argument("--description", required=True)
    ta.add_argument("--criterion", action="append", required=True)
    for name in ("show", "stop", "resume", "retry", "errors"):
        task.add_parser(name).add_argument("id", type=int)

    lg = top.add_parser("log")
    lg.add_argument("attempt_id", type=int)
    lg.add_argument("--follow", "-f", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        code = asyncio.run(run(args))
    except p.ApiError as exc:
        print(f"ошибка: {exc.message} ({exc.code})", file=sys.stderr)
        code = 1
    except CliError as exc:
        print(f"ошибка: {exc}", file=sys.stderr)
        code = 1
    except ConnectionLost:
        print("ошибка: соединение со службой потеряно", file=sys.stderr)
        code = 1
    except KeyboardInterrupt:
        code = 130
    sys.exit(code)


if __name__ == "__main__":
    main()
