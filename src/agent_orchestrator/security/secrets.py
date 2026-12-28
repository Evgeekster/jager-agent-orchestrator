"""Finds secrets in a DEV attempt's changes before they become a commit."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from agent_orchestrator.diffs import DiffReader

KEY_HEADER = r"-----BEGIN (?:[A-Z0-9]{1,20} ){0,4}PRIVATE KEY(?: BLOCK)?-----"
PRIVATE_KEY = "закрытый ключ"
URL_PASSWORD = "пароль в адресе"
OWN_TOKEN = "токен сервиса"
PATTERNS: dict[str, str] = {
    "токен GitHub": r"gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{40,255}",
    "токен GitLab": r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_.-]{20,255}",
    "токен npm": r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}(?![A-Za-z0-9])",
    "ключ Anthropic": r"sk-ant-[A-Za-z0-9_-]{20,255}",
    "ключ OpenAI": r"(?<![A-Za-z0-9])sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,255}",
    "ключ Stripe": r"(?<![A-Za-z0-9])[sr]k_live_[A-Za-z0-9]{16,255}",
    "ключ AWS": r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])",
    "ключ Google": r"(?<![A-Za-z0-9])AIza[A-Za-z0-9_-]{35}",
    "токен Slack": r"xox[abeoprs]-[A-Za-z0-9-]{10,255}",
    "токен бота Telegram": r"(?<![0-9A-Za-z])[0-9]{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])",
}
_COMPILED = {kind: re.compile(pattern) for kind, pattern in PATTERNS.items()}
ANY_KEY = re.compile("|".join(PATTERNS.values()))
_BEGIN = re.compile(KEY_HEADER)
_URL_LOGIN = re.compile(r"""(?<=://)([^\s/:@"'<>]{0,64}):([^\s/@"'<>]{3,128})@([^\s/:"'<>?#]{1,100})""")
_ANY = re.compile("|".join([ANY_KEY.pattern, KEY_HEADER, "://"]))

# Values written in documentation and templates. Chance hits in a real key are about 1 in 10 000.
_DOCUMENTED = {
    "110201543:" + "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",  # core.telegram.org/bots
    "AKIA" + "IOSFODNN7EXAMPLE", "AKIA" + "I44QH8DHBEXAMPLE", "ASIA" + "IOSFODNN7EXAMPLE",  # docs.aws.amazon.com
}
_PREFIX = re.compile(
    r"gh[pousr]_|github_pat_|glpat-|npm_|sk-ant-(?:(?:api|oat|sid|admin)\d\d-)?|sk-(?:proj|svcacct|admin)-|[sr]k_live_|"
    r"AKIA|ASIA|AIza|xox[abeoprs]-|[0-9]{8,10}:"
)
_PLACEHOLDER = re.compile(
    r"example|your|change.?me|placeholder|dummy|redacted|insert|replace|x{4,}|\*{2,}|0{8,}", re.IGNORECASE
)
# All that may stand beside such a word: anything else could be the real value.
_FILLER = re.compile(
    _PLACEHOLDER.pattern + r"|access|account|anthropic|api|app|aws|bot|code|fake|github|gitlab|goes|google|here|key|live|my|"
    r"npm|oauth|openai|pass(?:word)?|personal|project|real|sample|secret|slack|stripe|telegram|test|the|this|token|user|"
    r"value|with|(.)\1{3,}|[^A-Za-z0-9]+", re.IGNORECASE
)
# A password that is a name to be filled in, as a whole: ${VAR}, $VAR, {name}, {quote(name)}, %s, %(name)s.
_TEMPLATE = re.compile(r"%[sd]|\$([A-Za-z_]\w*)|(?:\$\{|\{\{?|%\()([A-Za-z_][\w.()\[\]]*)(?:\}\}?|\)[sd])")
_EXAMPLE_HOST = re.compile(r"(?:[a-z0-9-]+\.)*(?:example(?:\.(?:com|net|org))?|localhost)|127\.0\.0\.1")  # RFC 2606
_USUAL_PASSWORDS = {
    "password", "pass", "passwd", "pwd", "secret", "s3cret", "token", "test", "testing", "admin", "root", "user",
    "guest", "postgres", "mysql", "mongo", "redis", "rabbitmq", "123", "1234", "12345", "123456",
}

# A private key counts only with material after its header: code and documentation name the header alone.
_ESCAPED_BREAK = re.compile(r"\\[nrt]")
_KEY_PART = re.compile(r"[A-Za-z0-9+/=]{20,}")
_KEYISH = re.compile(r"""[A-Za-z0-9+/=\s"'`,;()|>\\-]*|\s*(?:Proc-Type|DEK-Info|Version|Comment): .*""")
_KEY_PARTS = 5  # enough to tell one key from another: the first line is the same for many
_KEY_LINES = 40
_OVERLAP = 2048  # characters of a long line seen again with its next piece
HITS_MAX = 1000


@dataclass(frozen=True)
class SecretHit:
    file: str
    line: int  # 0: the file name itself
    kind: str  # never the value
    values: tuple[str, ...] = field(default=(), repr=False, compare=False)  # to look them up in the base commit


def mixed(text: str) -> bool:
    """Has a digit, an upper and a lower case letter: names and words rarely do."""
    return any(c.isdigit() for c in text) and any(c.isupper() for c in text) and any(c.islower() for c in text)


def is_placeholder(value: str) -> bool:
    """All of it, apart from the prefix of its kind: a real value with such a word beside it is real."""
    body = _PREFIX.sub("", value, count=1) if _PREFIX.match(value) else value
    return value in _DOCUMENTED or len(set(body)) <= 4 or _PLACEHOLDER.search(body) is not None and not _FILLER.sub("", body)


def _harmless_password(password: str) -> bool:
    if m := _TEMPLATE.fullmatch(password):
        return password.startswith("${") or not mixed(m[1] or m[2] or "")  # {S3curePa9s} is no name anybody would choose
    return password.lower() in _USUAL_PASSWORDS or is_placeholder(password)


def _harmless_login(m: re.Match[str]) -> bool:
    user, password, host = m[1], m[2], m[3].lower()
    return (
        password == user or _harmless_password(password) or _EXAMPLE_HOST.fullmatch(host) is not None
        or m.string.startswith("[::1]", m.start(3))
    )


def mask_url_passwords(text: str) -> str:
    return _URL_LOGIN.sub(lambda m: m[0] if _harmless_login(m) else f"{m[1]}:***@{m[3]}", text)


def path_excepted(path: str, exceptions: Iterable[str]) -> bool:
    return any(path == e or fnmatch.fnmatchcase(path, e) for e in exceptions if e)


@dataclass
class _Key:
    file: str
    line: int
    parts: list[str] = field(default_factory=list)
    seen: int = 0


class SecretScanner(DiffReader):
    """`known`: the service's own tokens, found in any usual encoding and never excepted. An exception is the
    exact text found or a path (glob); a private key is excepted by its path only."""

    def __init__(self, known: Sequence[str], exceptions: Iterable[str]) -> None:
        from .redact import Redactor  # it builds on the patterns above

        super().__init__()
        self._own = Redactor(known)
        self._allowed = [e for e in exceptions if e]
        self._hits: dict[tuple[str, int, str], SecretHit] = {}
        self._key: _Key | None = None
        self._tail = ""

    @property
    def hits(self) -> list[SecretHit]:
        return list(self._hits.values())

    def _hit(self, file: str, line: int, kind: str, *values: str) -> None:
        file = self._own.redact(file)
        old = self._hits.get((file, line, kind))
        if old is None and len(self._hits) >= HITS_MAX:
            return
        self._hits[file, line, kind] = SecretHit(file, line, kind, (old.values if old else ()) + values)

    def header(self, line: str) -> None:
        self._end_key()
        if line.startswith("diff --git "):
            self._check(line.rpartition(" b/")[2], 0, line)

    def content(self, mark: str, piece: bytes, start: bool, end: bool) -> None:
        if mark != "+":
            self._end_key()
            return
        fresh = text = piece.decode("utf-8", "replace").replace("\0", "")  # UTF-16
        if not start:
            text = self._tail + text
        self._tail = "" if end else text[-_OVERLAP:]
        if self._key is not None:
            self._key_text(fresh)
        self._check(self.file, self.number, text)

    def close(self) -> None:
        super().close()
        self._end_key()

    def _check(self, file: str, line: int, text: str) -> None:
        if self._own.known(text) != text:
            self._hit(file, line, OWN_TOKEN)
        if not _ANY.search(text) or path_excepted(file, self._allowed):
            return
        for kind, pattern in _COMPILED.items():
            for m in pattern.finditer(text):
                if m[0] not in self._allowed and not is_placeholder(m[0]) and self._own.known(m[0]) == m[0]:
                    self._hit(file, line, kind, m[0])
        for m in _URL_LOGIN.finditer(text):
            if (
                not _harmless_login(m) and m[0] not in self._allowed and m[2] not in self._allowed
                and ANY_KEY.search(m[2]) is None and self._own.known(m[2]) == m[2]
            ):
                self._hit(file, line, URL_PASSWORD, m[0])
        begins = list(_BEGIN.finditer(text))
        for m, following in zip(begins, [*begins[1:], None]):
            self._end_key()
            self._key = _Key(file, line)
            self._key_text(text[m.end():following.start() if following else None])

    def _key_text(self, text: str) -> None:
        key = self._key
        assert key is not None
        body, end, _ = _ESCAPED_BREAK.sub(" ", text).partition("-----END ")
        for m in _KEY_PART.finditer(body):
            if len(key.parts) < _KEY_PARTS and mixed(m[0]) and not is_placeholder(m[0]):
                key.parts.append(m[0])
        key.seen += 1
        if end or key.seen > _KEY_LINES or len(key.parts) >= _KEY_PARTS or not _KEYISH.fullmatch(body):
            self._end_key()

    def _end_key(self) -> None:
        key, self._key = self._key, None
        if key is not None and key.parts:
            self._hit(key.file, key.line, PRIVATE_KEY, *key.parts)


def scan_diff(diff: str, known: Sequence[str], exceptions: Iterable[str]) -> list[SecretHit]:
    scanner = SecretScanner(known, exceptions)
    scanner.feed(diff.encode("utf-8", "replace"))
    scanner.close()
    return scanner.hits


class OwnTokenSearch:
    """Whether a stream of bytes holds one of the service's own tokens."""

    def __init__(self, known: Sequence[str]) -> None:
        from .redact import Redactor

        self._own, self._tail, self.found = Redactor(known), "", False

    def feed(self, data: bytes) -> None:
        text = self._tail + data.decode("utf-8", "replace").replace("\0", "")
        self.found = self.found or self._own.known(text) != text
        self._tail = text[-_OVERLAP:]

    def close(self) -> None: ...
