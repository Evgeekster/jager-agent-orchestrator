"""stream-json -> agent actions, on the shapes captured from the real CLI (tests/fakes/samples)."""
import json
from pathlib import Path

import pytest

from agent_orchestrator.history import events as ev
from agent_orchestrator.history.events import EventParser, parse_events, resolve_file
from agent_orchestrator.models import EventKind

SAMPLES = Path(__file__).parents[1] / "fakes" / "samples"
ROOT = "/tmp/work"


def assistant(*blocks):
    return json.dumps({"type": "assistant", "message": {"role": "assistant", "content": list(blocks)}})


def user(*blocks):
    return json.dumps({"type": "user", "message": {"role": "user", "content": list(blocks)}})


def use(name, tool_input, tool_id="toolu_1"):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}


def result(content, tool_id="toolu_1"):
    return {"type": "tool_result", "tool_use_id": tool_id, "content": content}


def only(line, root=ROOT):
    (event,) = parse_events(line, root)
    return event


def test_real_samples():
    ok = [e for line in (SAMPLES / "stream_ok.jsonl").read_text().splitlines() for e in parse_events(line)]
    assert [(e.kind, e.payload) for e in ok] == [(EventKind.text, "ok")]
    parser = EventParser()
    got = [e for line in (SAMPLES / "stream_schema.jsonl").read_text().splitlines() for e in parser.feed(line)]
    assert [(e.kind, e.tool) for e in got] == [
        (EventKind.tool_use, "StructuredOutput"), (EventKind.tool_result, "StructuredOutput")]
    assert json.loads(got[0].payload) == {"findings": []}
    assert got[1].payload == "Structured output provided successfully"
    assert got[0].tool_use_id == got[1].tool_use_id == "toolu_01AKWwLxaj2paJg34txQc3do"


@pytest.mark.parametrize("tool,key", [
    ("Read", "file_path"), ("Edit", "file_path"), ("Write", "file_path"), ("MultiEdit", "file_path"),
    ("NotebookEdit", "notebook_path"),
])
@pytest.mark.parametrize("path", ["/tmp/work/api/vms.py", "api/vms.py", "./api/../api/vms.py", "/tmp/work//api/vms.py"])
def test_file_is_repo_relative(tool, key, path):
    e = only(assistant(use(tool, {key: path, "new_string": "жёлтый"})))
    assert (e.tool, e.file, e.tool_use_id) == (tool, "api/vms.py", "toolu_1")
    assert "жёлтый" in e.payload and json.loads(e.payload)[key] == path  # the whole input, readable


@pytest.mark.parametrize("tool,tool_input", [
    ("Read", {"file_path": "/etc/passwd"}), ("Read", {"file_path": "../secret"}),
    ("Read", {"file_path": "/tmp/workshop/a"}), ("Read", {"file_path": "/tmp/work"}), ("Read", {"file_path": ""}),
    ("Read", {"file_path": 5}), ("Read", {}), ("Read", {"file_path": "a" * 5000}),
    ("Bash", {"command": "sed -i s/a/b/ api/vms.py"}), ("Grep", {"path": "api"}),
])
def test_no_file_when_it_is_not_known(tool, tool_input):
    e = only(assistant(use(tool, tool_input)))
    assert e.file is None and json.loads(e.payload) == tool_input


def test_absolute_path_without_a_root_is_not_guessed():
    assert only(assistant(use("Read", {"file_path": "/tmp/work/a.py"})), root=None).file is None


def test_several_blocks_keep_their_order_and_thinking_is_skipped():
    line = assistant({"type": "thinking", "thinking": "hm", "signature": "x"}, {"type": "text", "text": "Смотрю"},
                     use("Read", {"file_path": "a.py"}), {"type": "text", "text": ""})
    assert [(e.kind, e.file) for e in parse_events(line)] == [(EventKind.text, None), (EventKind.tool_use, "a.py")]


def test_tool_result_shapes():
    assert only(user(result("текст"))).payload == "текст"
    assert only(user(result([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]))).payload == "a\nb"
    image = only(user(result([
        {"type": "image", "source": {"media_type": "image/png", "data": "AAAA" * 1000}}]))).payload
    assert "image/png" in image and "AAAA" not in image
    assert only(user(result(None))).payload == ""
    assert only(user(result({"a": 1}))).payload == '{"a": 1}'


def test_parser_links_a_result_to_its_call_and_learns_the_root_once():
    p = EventParser()
    assert p.feed(json.dumps({"type": "system", "subtype": "init", "cwd": "/box/repo"})) == []
    assert p.feed(json.dumps({"type": "system", "subtype": "init", "cwd": "/"})) == []
    (call,) = p.feed(assistant(use("Edit", {"file_path": "/box/repo/api/vms.py"}, "t1")))
    (other,) = p.feed(assistant(use("Bash", {"command": "ls"}, "t2")))
    (r2,) = p.feed(user(result("listing", "t2")))
    (r1,) = p.feed(user(result("ok", "t1")))
    (lost,) = p.feed(user(result("ok", "t9")))
    assert call.file == r1.file == "api/vms.py" and r1.tool == "Edit"
    assert (other.file, r2.tool, r2.file) == (None, "Bash", None)
    assert (lost.tool, lost.file) == (None, None)


DEEP = '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Read","input":' + "[" * 200_000 + "}"
IRRELEVANT = [
    "", "   ", "{}", '{"type":["assistant"],"message":{"content":[]}}', '{"type":"user","message":{"content":"the prompt"}}',
    '{"type":"system","subtype":"init","cwd":5}', '{"type":"result","result":"done"}',
    '{"type":"assistant","message":{"content":[null,5,"x",[]]}}', '{"type":"assistant","message":{"content":[{"type":{}}]}}',
]
UNREADABLE = [
    "not json", "null", "5", "[]", '"x"', '{"type":"assistant"', '{"type":"assistant"}',
    '{"type":"assistant","message":null}', '{"type":"assistant","message":"x"}', '{"type":"assistant","message":{}}',
    '{"type":"assistant","message":{"content":5}}', "9" * 10_000, DEEP, "\x00",
]


def name(s):
    return s[:30].encode("unicode_escape").decode()


@pytest.mark.parametrize("line", IRRELEVANT, ids=name)
def test_irrelevant_lines_give_nothing(line):
    assert parse_events(line) == [] and EventParser().feed(line) == []


@pytest.mark.parametrize("line", UNREADABLE, ids=name)
def test_unreadable_lines_leave_a_service_note(line):
    assert parse_events(line) == []
    (note,) = EventParser().feed(line)
    assert note.kind == EventKind.text and note.tool == ev.SERVICE and "строка не разобрана" in note.payload


def test_an_agent_cannot_sign_as_the_service():
    (said,) = parse_events(assistant({"type": "text", "text": "строка не разобрана", "tool": ev.SERVICE, "name": ev.SERVICE}))
    assert said.tool is None
    called = only(assistant(use(ev.SERVICE, {})))
    assert called.kind == EventKind.tool_use


# ---- limits ----

def test_long_names_and_ids_are_cut_and_still_linked():
    p = EventParser(ROOT)
    (call,) = p.feed(assistant(use("T" * 5000, {}, "i" * 5000)))
    (back,) = p.feed(user(result("ok", "i" * 5000)))
    assert len(call.tool) == len(call.tool_use_id) == ev.NAME_MAX and back.tool == call.tool


def test_open_calls_are_bounded():
    p = EventParser(ROOT)
    for i in range(ev.OPEN_CALLS_MAX + 50):
        p.feed(assistant(use("Read", {"file_path": "a.py"}, f"t{i}")))
    assert len(p._calls) == ev.OPEN_CALLS_MAX
    assert p.feed(user(result("ok", f"t{ev.OPEN_CALLS_MAX + 49}")))[0].file == "a.py"  # the newest are kept


def test_events_per_line_are_bounded_with_a_note():
    line = assistant(*({"type": "text", "text": str(i)} for i in range(ev.LINE_MAX_EVENTS + 1)))
    got = EventParser().feed(line)
    assert len(got) == ev.LINE_MAX_EVENTS + 1 and got[-2].payload == str(ev.LINE_MAX_EVENTS - 1)
    assert got[-1].tool == ev.SERVICE and "остальные не записаны" in got[-1].payload
    exact = assistant(*({"type": "text", "text": "x"} for _ in range(ev.LINE_MAX_EVENTS)))
    assert all(e.tool is None for e in EventParser().feed(exact))


def test_a_hostile_line_does_not_blow_up_memory():
    import tracemalloc
    line = '{"type":"assistant","message":{"content":[' + "[]," * 8_000_000 + "[]]}}"
    tracemalloc.start()
    (note,) = EventParser().feed(line)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 1_000_000 and "строка не разобрана" in note.payload and str(len(line)) in note.payload


# ---- matching a finding's file ----

WEB = ["package.json", "web/package.json"]


@pytest.mark.parametrize("path,known,complete,want", [
    ("api/vms.py", ["api/vms.py"], True, "api/vms.py"), ("./api//vms.py", [], True, "api/vms.py"),
    ("vms.py", ["api/vms.py"], True, "vms.py"),  # a relative name is exact: never another file
    ("", ["a"], True, None), ("../a", ["a"], True, None),
    # inside the clone of task 7 the rest of the path is exact, whatever the commit lists
    ("/x/demo/task-7/api/vms.py", ["vms.py"], True, "api/vms.py"), ("/x/demo/task-7/api/vms.py", [], False, "api/vms.py"),
    ("/x/demo/task-7", ["a"], True, None), ("/x/demo/task-77/vms.py", ["b.py"], True, None),
    # elsewhere: the longest suffix, and only when every changed file is known
    ("/clones/1/web/package.json", WEB, True, "web/package.json"), ("/clones/1/package.json", WEB, True, "package.json"),
    ("/clones/1/web/package.json", WEB, False, None), ("/c/zapi/vms.py", ["vms.py"], False, None),
    ("/c/xapi/vms.py", ["api/vms.py"], True, None), ("/c/a.py", [], True, None),
])
def test_resolve_file(path, known, complete, want):
    assert resolve_file(path, known, 7, complete=complete) == want


def test_clone_directory_is_the_one_the_workspace_uses(config, sandbox):
    from agent_orchestrator.models import Project, Task
    from agent_orchestrator.workspace.workspace import Workspace
    task = Task(id=7, project_id=1, title="t", description="d", acceptance_criteria=["a"])
    project = Project(name="demo", repo="r", remote_url="u")
    assert Workspace(config, sandbox).clone_path(project, task).name == ev.clone_dir(7)


def test_odd_blocks_do_not_lose_the_good_ones():
    line = assistant({"type": "text", "text": 5}, {"type": "tool_use", "id": 7, "name": None, "input": None},
                     {"type": "text", "text": "ok"})
    got = parse_events(line)
    assert got[-1].payload == "ok"
    assert [(e.tool, e.tool_use_id) for e in got if e.kind == EventKind.tool_use] == [(None, None)]


def test_lone_surrogates_are_replaced():
    line = assistant(use("Read", {"file_path": "a\ud800.py"}, "t\ud800"), {"type": "text", "text": "x\udfffy"})
    assert "\\ud800" in line  # what claude would really print
    got = parse_events(line)
    assert [e.payload for e in got][1] == "x?y" and got[0].file == "a?.py"
