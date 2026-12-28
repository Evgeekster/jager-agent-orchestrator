import base64
import json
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
        for part in key.replace("\n", "\\n").split("\\n") if name == "PEM" else [key]:
            assert part not in got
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
