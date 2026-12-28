import time

import pytest

from agent_orchestrator.security.secrets import SecretHit, SecretScanner, scan_diff
from agent_orchestrator.security.redact import Redactor
from tests.security import keys

KNOWN = "our-own-service-token-0001"


def diff(path, *added, start=1, removed=()):
    head = [f"diff --git a/{path} b/{path}", "--- /dev/null", f"+++ b/{path}", f"@@ -1,{len(removed)} +{start},{len(added)} @@"]
    return "\n".join([*head, *("-" + x for x in removed), *("+" + x for x in added)]) + "\n"


@pytest.mark.parametrize("name", list(keys.ALL))
def test_every_known_format_is_found_without_its_value(name):
    first, *more = f"k = '{keys.ALL[name]}'".split("\n")
    key = keys.ALL[name].split("\n")[-1 if more else 0]
    [hit] = scan_diff(diff("src/a.py", "ok", first, *more, start=10), [], [])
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


@pytest.mark.parametrize("lines", [
    [f'if "{keys.PEM_HEAD}" in text:', "    key = loadPrivateKeyFromTheConfiguredFilePath(text)"],
    [keys.PEM_HEAD, "...", keys.PEM_TAIL], [keys.PEM_HEAD, "MIIabc", keys.PEM_TAIL],
    [f"{keys.PEM_HEAD}\\n<your key>\\n{keys.PEM_TAIL}"],
    ["AKI" + "AIOSFODNN7EXAMPLE", "xox" + "b-your-bot-token", "gh" + "p_" + "x" * 36, "sk-" + "proj-" + "X" * 40],
    ["110201543:" + "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", "gl" + "pat-xxxxxxxxxxxxxxxxxxxx"],
    ["postgres://user:password@db/x", "postgres://app:app@db/x", "https://u:${PASSWORD}@h/", "redis://:%(pw)s@h/0",
     "https://name:<token>@h/", "postgres://app:Qw3rty-dev@localhost:5432/x", "https://user:secret1@example.com/"],
])
def test_mentions_and_placeholders_are_not_secrets(lines):
    assert scan_diff(diff("a", *lines), [], []) == []


@pytest.mark.parametrize("value", [
    keys.GITHUB + "example", keys.GITHUB + "x" * 20, "gh" + "p_your" + keys.BODY, keys.SLACK + "-your-token",
    keys.STRIPE + "0" * 16, keys.OPENAI + "-example", keys.AWS,
    "postgres://app:" + "Tr0ub4dor" + "example@db.prod/x", "postgres://app:" + "Tr0$ub4{dor@db.prod/x",
    "postgres://a:$" + "uperS3cret@db.corp/x", "postgres://a:{" + "S3curePa9s}@db.corp/x", "postgres://a:$" + "PASS-Tr0ub4dor@db.corp/x",
    "postgres://app:" + "Tr0ub4dor" + "@db.myexample.com/x", "postgres://app:" + "Tr0ub4dor" + "@localhost.evil.com/x",
])
def test_a_placeholder_word_beside_a_real_value_excuses_nothing(value):
    assert len(scan_diff(diff("a", value), [], [])) == 1


def test_a_key_with_a_placeholder_word_in_its_lines_is_a_key():
    assert scan_diff(diff("a", keys.PEM_HEAD, *["example" + b for b in keys.PEM_BODY[:3]]), [], [])


def test_more_placeholders_stay_quiet():
    lines = ["AKI" + "AI44QH8DHBEXAMPLE", "xox" + "b-your-slack-bot-token-here", "gh" + "p_" + "your_token_here".replace("_", "") * 3,
             "sk-" + "ant-your-api-key-goes-here", "xox" + "b-xxxxxxxxxxxx-xxxxxxxxxxxx-xxxxxxxx", "https://u:$PASS@h/", "https://u:$password@h/", "https://u:$db_pass@h/", "https://u:{pw}@h/",
             "https://u:${DB_PASS2}@h/", "https://u:{self.db_password}@h/", "https://u:{quote(password)}@h/", "https://u:{{password}}@h/",
             "https://u:changeme@h/", "https://u:Qw3rty9@[::1]:80/", "https://u:Qw3rty9@db.example.org/", "gl" + "pat-<your-token>"]
    assert scan_diff(diff("a", *lines), [], []) == []


def test_key_material_in_every_usual_form():
    head, body, tail = keys.PEM_HEAD, keys.PEM_BODY, keys.PEM_TAIL
    for lines in (
        [head, *body, tail], [head, *body], ["\\n".join([head, *body, tail])], [f"{head}{''.join(body)}{tail}"],
        [head, "Proc-Type: 4,ENCRYPTED", "DEK-Info: AES-128-CBC,00", "", *body, tail],
        [f'"{head}\\n"', *[f'"{b}\\n"' for b in body]], ["  " + x for x in [head, *body]],
    ):
        [hit] = scan_diff(diff("a", "x", *lines), [], [])
        assert hit.line == 2 and hit.values


def test_a_private_key_is_excepted_by_path_only():
    text = diff("tests/k.pem", *keys.PEM.split("\n"))
    assert len(scan_diff(text, [], [keys.PEM_HEAD, keys.PEM_BODY[0]])) == 1
    assert scan_diff(text, [], ["tests/*"]) == []
    odd = diff("app/[id]/k.pem", *keys.PEM.split("\n"))
    assert scan_diff(odd, [], ["app/[id]/k.pem"]) == []  # the exact path, although it reads as a glob


@pytest.mark.parametrize("chunk", [1, 7, 1000, 10**9])
def test_scan_does_not_depend_on_how_the_diff_arrives(chunk):
    long = "x" * 200_000 + " " + keys.GITHUB + " " + "y" * 100_000 + " " + keys.AWS
    raw = diff("a", "ok", *keys.PEM.split("\n"), long, KNOWN).encode()
    if chunk < 100:
        raw = raw.replace(b"x" * 199_000, b"").replace(b"y" * 99_000, b"")
    scanner = SecretScanner([KNOWN], [])
    for i in range(0, len(raw), chunk):
        scanner.feed(raw[i:i + chunk])
    scanner.close()
    assert {(h.line, h.kind) for h in scanner.hits} == {
        (2, "закрытый ключ"), (8, "токен GitHub"), (8, "ключ AWS"), (9, "токен сервиса")}


def test_scan_of_crafted_lines_is_quick():
    started = time.monotonic()
    for line in ("://" * 200_000, "://a:" * 100_000, "://" + "a" * 500_000, keys.PEM_HEAD * 20_000,
                 (keys.PEM_HEAD + "a" * 30) * 10_000):
        scan_diff(diff("a", line), [KNOWN], [])
        Redactor([KNOWN]).redact(line)
    assert time.monotonic() - started < 10
