import base64
import json
import random
import time
from urllib.parse import quote

import pytest

from agent_orchestrator.models import FindingIn, Outcome, Severity, StepResult
from agent_orchestrator.security.redact import Redactor
from tests.security import keys

TOKEN = "service/token+value:0123456789"


@pytest.fixture
def r():
    return Redactor([TOKEN, None, "", "short"])


def test_known_values_and_their_derived_forms(r):
    raw = TOKEN.encode()
    forms = [TOKEN, quote(TOKEN, safe=""), raw.hex(), raw.hex().upper()]
    for prefix in (b"", b"a", b"ab", b"x-access-token:", b"user:"):
        forms += [base64.b64encode(prefix + raw + b"tail").decode(), base64.urlsafe_b64encode(prefix + raw).decode()]
    for form in forms:
        got = r.redact(f"before {form} after")
        assert got.startswith("before ") and got.endswith(" after") and "***" in got, form
        visible = got.replace("***", "").removeprefix("before ").removesuffix(" after")
        assert len(visible) <= 26, (form, got)  # only what surrounds the token in the encoded text


def test_empty_and_short_values_change_nothing(r):
    text = "a short text, shortly"
    assert r.redact(text) == text and Redactor([]).redact(text) == text and r.redact("") == ""


@pytest.mark.parametrize("name", list(keys.ALL))
def test_known_formats(name):
    key = keys.ALL[name]
    for text in (f"x = '{key}'", json.dumps({"k": key})):
        got = Redactor([]).redact(text)
        assert "***" in got
        hidden = [keys.PEM_HEAD, *keys.PEM_BODY] if name == "PEM" else [keys.URL_PASSWORD if name == "URL" else key]
        assert not any(part in got for part in hidden)
    assert json.loads(Redactor([]).redact(json.dumps({"a": key, "b": "kept"})))["b"] == "kept"


def test_private_key_in_a_diff_and_without_an_end():
    diff = "\n".join("+" + ln for ln in ["KEY = '''", *keys.PEM.split("\n"), "'''", "next = 1"])
    got = Redactor([]).redact(diff)
    assert not any(b in got for b in keys.PEM_BODY) and "+next = 1" in got
    cut = "\n".join([keys.PEM_HEAD, *keys.PEM_BODY[:2], "Then plain words."])
    got = Redactor([]).redact(cut)
    assert keys.PEM_BODY[1] not in got and "Then plain words." in got


def test_private_key_printed_line_by_line():
    feed = Redactor([]).line_filter()
    got = [feed(x) for x in ["start", *keys.PEM.split("\n"), "end of file", keys.PEM_HEAD, keys.PEM_BODY[0], "ordinary words here"]]
    assert got[0] == "start" and got[7] == "end of file" and got[-1] == "ordinary words here"
    assert not any(b in " ".join(got) for b in keys.PEM_BODY)


def test_ordinary_text_is_untouched():
    text = "sk-learn AKIA ghp_ 12:30 deadbeef " + "a" * 40 + " https://example.com/x?y=1 0123456789abcdef0123456789abcdef01234567"
    assert Redactor([TOKEN]).redact(text) == text


def test_many_key_headers_do_not_hang():
    started = time.monotonic()
    Redactor([]).redact((keys.PEM_HEAD + "\nx y z\n") * 40_000)
    assert time.monotonic() - started < 5


def test_escaped_json_is_decoded_first(r):
    escaped = "".join(f"\\u{ord(c):04x}" for c in TOKEN)
    line = r.redact_line('{"type":"user","text":"' + escaped + '","n":1}')
    assert json.loads(line) == {"type": "user", "text": "***", "n": 1}
    assert TOKEN not in r.redact_line(escaped + " broken {") and "***" in r.redact_line(escaped + " broken {")
    assert r.redact_line("C:\\u0061bc plain") == "C:\\u0061bc plain"
    assert r.redact_line("[" * 100_000) == "[" * 100_000


def test_models_are_redacted_whole(r):
    res = StepResult(outcome=Outcome.fail, error=f"e {TOKEN}", block_reason=TOKEN, pr_url=f"https://x/{TOKEN}", findings=[
        FindingIn(severity=Severity.high, title=TOKEN, scenario=TOKEN, detail=TOKEN, file=f"a/{TOKEN}")])
    got = r.model(res)
    assert TOKEN not in got.model_dump_json() and got.outcome is Outcome.fail and isinstance(got, StepResult)
    assert r.known(f"{TOKEN} {keys.GITHUB}") == f"*** {keys.GITHUB}"


PROBE = """
import time
from agent_orchestrator.security.redact import Redactor
from tests.security.keys import PEM_HEAD
gap = " " * 100_000
for tail in (".", "\\\\n.", "+ - ."):
    Redactor([]).redact(PEM_HEAD + gap + tail)
    Redactor([]).redact(PEM_HEAD + "+ -" * 30_000 + tail)
    feed = Redactor([]).line_filter()
    feed(PEM_HEAD)
    feed(gap + tail)
    feed(PEM_HEAD)
    feed("Comment: " + gap + tail)
"""


def test_a_key_header_followed_by_spaces_does_not_hang():
    import subprocess
    import sys

    subprocess.run([sys.executable, "-c", PROBE], check=True, timeout=10)  # a stuck regex cannot be interrupted


FILES = ["diff --git a/{0} b/{0}", "index 1111111..2222222 100644", "--- a/{0}", "+++ b/{0}"]
LINES = ["x = 1", "", "    return", "pass", "os.system('evil')", "}", "abcd", keys.PEM_HEAD, keys.PEM_TAIL, *keys.PEM_BODY,
         keys.PEM_TAIL + " evil()", keys.PEM_HEAD + keys.PEM_BODY[0] + keys.PEM_TAIL + "; evil()", f"k = '{keys.GITHUB}'",
         "\\n".join([keys.PEM_HEAD, *keys.PEM_BODY]), TOKEN, keys.URL, "--- a/x", "+++ b/x", "@@ -1 +1 @@", "diff --git a/x b/x"]


def random_diff(rnd):
    out = []
    for n in range(rnd.randint(1, 4)):
        out += [x.format(f"f{n}.py") for x in FILES]
        for _ in range(rnd.randint(1, 3)):
            body = [rnd.choice("+- ") + rnd.choice(LINES) for _ in range(rnd.randint(1, 12))]
            old, new = sum(b[0] in "- " for b in body), sum(b[0] in "+ " for b in body)
            out += [f"@@ -1,{old} +1,{new} @@ def f():", *body]
    return "\n".join(out) + "\n"


def shape(diff):
    return [ln if ln.startswith(("diff --git", "index", "@@")) else ln[:1] for ln in diff.split("\n")]


@pytest.mark.parametrize("seed", range(300))
def test_a_redacted_diff_keeps_files_hunks_lines_and_signs(r, seed):
    text = random_diff(random.Random(seed))
    got = r.redact(text)
    assert shape(got) == shape(text)
    assert r.redact(got) == got  # the store redacts again
    assert got.count("evil") == text.count("evil") and got.count("return") == text.count("return")
    assert TOKEN not in got and keys.GITHUB not in got and keys.URL_PASSWORD not in got


def test_an_end_line_planted_in_another_file_hides_nothing():
    text = "\n".join([
        *[x.format("docs.md") for x in FILES], "@@ -1,2 +1,2 @@", " " + keys.PEM_HEAD, "-old", "+new",
        *[x.format("m.py") for x in FILES], "@@ -0,0 +1,2 @@", "+import os", "+os.system('evil')",
        *[x.format("z.md") for x in FILES], "@@ -0,0 +1 @@", "+" + keys.PEM_TAIL + " after()", "",
    ])
    assert Redactor([]).redact(text) == text.replace(keys.PEM_HEAD, "***")


@pytest.mark.parametrize("prefix", ["", "+", "-", " ", "    12→", "12:", "  "])
def test_a_key_is_masked_however_its_lines_are_prefixed(prefix):
    text = "\n".join(prefix + x for x in keys.PEM.split("\n"))
    got = Redactor([]).redact(text)
    assert not any(b in got for b in keys.PEM_BODY) and got.split("\n")[1] == prefix + "***"


def test_a_key_goes_on_in_the_next_hunk_of_the_same_file_only():
    body = keys.PEM_BODY
    code = ["import os", "os.system('evil')", "return", "pass", "loadPrivateKeyFromFile", "src/agent/orchestrator/security/redact/x/y/z",
            "d41d8cd98f00b204e9800998ecf8427e" * 2, f"k = '{body[0]}'"]
    tail = ["-" + body[2], "+" + body[1], " " + body[3], " " + keys.PEM_TAIL, "+evil()", "+" + body[1]]
    text = "\n".join([*[x.format("k.pem") for x in FILES], "@@ -1,2 +1,2 @@", " " + keys.PEM_HEAD, "+" + body[0],
                      "@@ -20,9 +20,9 @@ x", *["+" + c for c in code], "@@ -40,3 +40,5 @@", *tail,
                      *[x.format("other") for x in FILES], "@@ -1 +1 @@", "+" + body[0]])
    got = Redactor([]).redact(text).split("\n")
    want = text.split("\n")
    masked = {i for i, (a, b) in enumerate(zip(got, want)) if a != b}
    start = want.index("@@ -40,3 +40,5 @@")
    assert masked == {5, 6, start + 1, start + 2, start + 3, start + 4}
    assert got[start + 1:start + 4] == ["-***", "+***", " ***"]


def test_a_key_left_open_is_masked_later_in_the_file_whatever_stands_between():
    code = [f"x{i} = call(a, b)" for i in range(9)] + ["ParseRSA256SignatureFromKey1", "return"]
    text = "\n".join([*[x.format("k") for x in FILES], "@@ -1,2 +1,2 @@", "+" + keys.PEM_HEAD, "+" + keys.PEM_BODY[0],
                      *[" " + c for c in code], "@@ -90,2 +90,2 @@", "+" + keys.PEM_BODY[1], "+" + keys.PEM_BODY[3], "+" + keys.PEM_TAIL])
    want = text.split("\n")
    got = Redactor([]).redact(text).split("\n")
    assert [i for i, (a, b) in enumerate(zip(got, want)) if a != b] == [len(FILES) + 1, len(FILES) + 2, len(want) - 3, len(want) - 2, len(want) - 1]
