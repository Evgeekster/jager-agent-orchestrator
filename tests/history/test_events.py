"""stream-json -> agent actions, on the shapes captured from the real CLI (tests/fakes/samples)."""
import json
from pathlib import Path

import pytest

from agent_orchestrator.history.events import EventParser, parse_events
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


@pytest.mark.parametrize("line", [
    "", "   ", "not json", "null", "5", "[]", '"x"', "{}", '{"type":"assistant"', '{"type":"assistant"}',
    '{"type":"assistant","message":null}', '{"type":"assistant","message":"x"}', '{"type":"assistant","message":{}}',
    '{"type":"assistant","message":{"content":5}}', '{"type":"assistant","message":{"content":[null,5,"x",[]]}}',
    '{"type":["assistant"],"message":{"content":[]}}', '{"type":"assistant","message":{"content":[{"type":{}}]}}',
    '{"type":"user","message":{"content":"the prompt"}}', '{"type":"system","subtype":"init","cwd":5}',
    "9" * 10_000, DEEP, "\x00", '{"type":"result","result":"done"}',
], ids=lambda s: s[:30].encode("unicode_escape").decode())
def test_malformed_and_irrelevant_lines_give_nothing(line):
    assert parse_events(line) == [] and EventParser().feed(line) == []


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
