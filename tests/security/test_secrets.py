import pytest

from agent_orchestrator.security.secrets import SecretHit, scan_diff
from tests.security import keys

KNOWN = "our-own-service-token-0001"


def diff(path, *added, start=1, removed=()):
    head = [f"diff --git a/{path} b/{path}", "--- /dev/null", f"+++ b/{path}", f"@@ -1,{len(removed)} +{start},{len(added)} @@"]
    return "\n".join([*head, *("-" + x for x in removed), *("+" + x for x in added)]) + "\n"


@pytest.mark.parametrize("name", list(keys.ALL))
def test_every_known_format_is_found_without_its_value(name):
    key = keys.ALL[name].split("\n")[0]
    [hit] = scan_diff(diff("src/a.py", "ok", f"k = '{key}'", start=10), [], [])
    assert (hit.file, hit.line) == ("src/a.py", 11) and hit.kind
    assert key not in repr(hit)


def test_only_added_lines_count():
    text = diff("a", "clean", removed=[keys.GITHUB]) + diff("b", "x", keys.AWS)
    assert [(h.file, h.line) for h in scan_diff(text, [], [])] == [("b", 2)]


def test_lines_that_look_like_headers_are_content():
    text = diff("a.txt", "++ b/fake.txt", "-- /dev/null", "@@ -1 +1 @@", keys.SLACK, "a\fb\u2028c", keys.AWS)
    assert [(h.file, h.line) for h in scan_diff(text, [], [])] == [("a.txt", 4), ("a.txt", 6)]


def test_known_token_in_any_form_has_no_exceptions():
    import base64

    encoded = base64.b64encode(f"x-access-token:{KNOWN}".encode()).decode()
    text = diff("a", KNOWN, encoded)
    assert [h.line for h in scan_diff(text, [KNOWN], [KNOWN, encoded, "a", "*"])] == [1, 2]


def test_exceptions_by_value_and_by_path():
    text = diff("tests/data/k.txt", keys.GITHUB, keys.AWS)
    assert [h.line for h in scan_diff(text, [], [keys.GITHUB])] == [2]
    assert scan_diff(text, [], ["tests/data/*"]) == []
    assert len(scan_diff(text, [], ["", "gh", "tests"])) == 2


def test_utf16_quoted_paths_and_secret_names():
    assert scan_diff(diff("a", "\0".join(keys.GITHUB)), [], [])
    quoted = diff("x", keys.AWS).replace("+++ b/x", '+++ "b/\\320\\257 \\"q\\".txt"')
    assert scan_diff(quoted, [], [])[0].file == 'Я "q".txt'
    [hit] = scan_diff(f"diff --git a/{keys.GITHUB} b/{keys.GITHUB}\nnew file mode 100644\n", [], [])
    assert keys.GITHUB not in repr(hit) and hit.line == 0
    assert SecretHit("a", 1, "k").file == "a"
