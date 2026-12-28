import pytest

from agent_orchestrator.api import protocol as p


def test_request_roundtrip():
    req = p.Request(id=1, method=p.TASK_LIST, params={"project_id": 2})
    raw = p.encode(req)
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1
    assert p.decode(raw) == req


def test_response_result_roundtrip():
    resp = p.Response(id=3, result={"lines": [], "next_seq": 0})
    assert p.decode(p.encode(resp)) == resp


def test_response_error_roundtrip():
    resp = p.Response(id=4, error=p.ErrorBody(code=p.NOT_FOUND, message="no task"))
    out = p.decode(p.encode(resp))
    assert isinstance(out, p.Response)
    assert out.error is not None and out.error.code == "not_found"


def test_event_roundtrip():
    ev = p.Event(event=p.HELLO, data={"protocol": p.PROTOCOL_VERSION, "service_version": "0.1.0"})
    assert p.decode(p.encode(ev)) == ev


def test_decode_accepts_str_and_no_newline():
    assert isinstance(p.decode('{"id": 1, "method": "subscribe", "params": {}}'), p.Request)


def test_request_params_default_empty():
    out = p.decode(b'{"id": 1, "method": "project.list"}\n')
    assert isinstance(out, p.Request) and out.params == {}


@pytest.mark.parametrize(
    "line",
    [b"", b"not json\n", b"[1,2]\n", b'{"foo": 1}\n', b'{"id": "x", "method": "a"}\n', b"\xff\xfe\n"],
)
def test_malformed_raises(line):
    with pytest.raises(p.ProtocolError):
        p.decode(line)


def test_log_read_limits():
    assert p.LOG_READ_DEFAULT_LIMIT == 500
    assert p.LOG_READ_MAX_LIMIT == 5000


def test_api_error_carries_code():
    e = p.ApiError(p.INVALID_STATE, "nope")
    assert e.code == "invalid_state" and e.message == "nope"


def test_constants():
    assert p.PROTOCOL_VERSION == 2
    assert {p.PROJECT_LIST, p.SUBSCRIBE, p.LOG_READ} <= set(p.METHODS)
    assert set(p.EVENTS) == {"task_changed", "attempt_changed", "log", "service_stopping", "hello"}
    assert set(p.ERROR_CODES) == {
        "bad_request", "unknown_method", "not_found", "invalid_state", "validation_error", "internal",
    }


def test_error_response_with_null_id_roundtrip():
    resp = p.Response(id=None, error=p.ErrorBody(code=p.BAD_REQUEST, message="bad line"))
    raw = p.encode(resp)
    assert b'"id":null' in raw
    out = p.decode(raw)
    assert isinstance(out, p.Response) and out.id is None and out.error.code == "bad_request"


@pytest.mark.parametrize("raw", [b'{"id": "1", "method": "a"}\n', b'{"id": true, "method": "a"}\n',
                                 b'{"id": 1.5, "method": "a"}\n', b'{"id": "1", "result": 1}\n'])
def test_ids_are_strict_ints(raw):
    with pytest.raises(p.ProtocolError):
        p.decode(raw)


def test_task_errors_method_and_roundtrip():
    from agent_orchestrator.models import ErrorReport, FindingStatus, Severity, Step

    assert p.TASK_ERRORS == "task.errors" and p.TASK_ERRORS in p.METHODS
    req = p.Request(id=1, method=p.TASK_ERRORS, params={"task_id": 3})
    assert p.decode(p.encode(req)) == req
    e = ErrorReport(
        finding_id=1, severity=Severity.high, title="t", scenario="s", file="a.py", line=1,
        attempt_id=2, attempt_step=Step.REVIEW, attempt_number=1, status=FindingStatus.open,
        task_id=3, task_title="T",
    )
    resp = p.Response(id=1, result={"errors": [e.model_dump(mode="json")]})
    out = p.decode(p.encode(resp))
    assert [ErrorReport.model_validate(x) for x in out.result["errors"]] == [e]
    assert hasattr(p.ServiceFacade, "task_errors")


def test_task_detail_findings_are_error_reports():
    from agent_orchestrator.models import ErrorReport

    assert p.TaskDetail.model_fields["open_findings"].annotation == list[ErrorReport]
