from __future__ import annotations

import json
import logging
import warnings

import pytest

from zaaf_console_managed.logs import MAX_VALUE_CHARS, library_logs_as_json, log


def test_log_writes_allowed_fields_only(capsys: pytest.CaptureFixture[str]) -> None:
    log("request", request_id="r1", method="GET", status=200, duration_ms=1.5, subject="alice", code=None)
    record = json.loads(capsys.readouterr().err)
    assert record["event"] == "request"
    assert record["level"] == "info"
    assert record["request_id"] == "r1"
    assert record["status"] == 200
    assert "code" not in record
    assert record["ts"].endswith("Z")


def test_log_refuses_a_field_that_could_hold_a_secret() -> None:
    for field in ("token", "cookie", "body", "authorization", "state", "code_verifier"):
        with pytest.raises(TypeError, match="not allowed"):
            log("request", **{field: "x"})


def test_a_route_with_a_query_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(TypeError, match="route template"):
        log("request", route="/auth/callback?code=XYZ&state=S")
    assert capsys.readouterr().err == ""
    log("request", route="/api/managed/sets/{id}")
    assert json.loads(capsys.readouterr().err)["route"] == "/api/managed/sets/{id}"


def test_free_text_values_are_cut(capsys: pytest.CaptureFixture[str]) -> None:
    log("request", subject="a" * 5000, status=200)
    record = json.loads(capsys.readouterr().err)
    assert record["subject"] == "a" * MAX_VALUE_CHARS
    assert record["status"] == 200


# --- library logging (uvicorn, httpx, asyncio, warnings) as JSON events without the message -------


def _records(err: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in err.splitlines()]


def test_library_records_become_json_events_and_the_message_is_dropped(capsys: pytest.CaptureFixture[str]) -> None:
    with library_logs_as_json():
        logging.getLogger("httpx").warning("HTTP Request: %s %s", "POST", "https://idp.internal/token?code=svc_secret")
        logging.getLogger("uvicorn.error").info("Started server process [%d]", 4242)
        logging.getLogger("uvicorn.error").info("Uvicorn running on %s://%s:%d (Press CTRL+C to quit)", "http", "10.9.8.7", 6543)
        logging.getLogger("uvicorn.error").error("bind failed on %s", "10.9.8.7", exc_info=OSError("[Errno 48] address already in use 10.9.8.7"))
        try:
            raise ValueError("svc_secret")
        except ValueError:
            logging.getLogger("asyncio").exception("Task exception was never retrieved %s", "svc_secret")
        logging.getLogger("some.library").warning("token=%s", "svc_secret")
        logging.getLogger("uvicorn.access").info('%s - "GET /auth/callback?code=svc_secret HTTP/1.1" 302', "10.9.8.7")  # below WARNING: dropped
    err = capsys.readouterr().err
    for secret in ("idp.internal", "10.9.8.7", "6543", "svc_secret", "4242", "Traceback"):
        assert secret not in err
    assert [{k: v for k, v in r.items() if k != "ts"} for r in _records(err)] == [
        {"level": "warn", "event": "library_log", "reason": "httpx"},
        {"level": "info", "event": "server_started", "reason": "uvicorn.error"},
        {"level": "info", "event": "listening", "reason": "uvicorn.error"},
        {"level": "error", "event": "library_log", "reason": "uvicorn.error:OSError"},
        {"level": "error", "event": "library_log", "reason": "asyncio:ValueError"},
        {"level": "warn", "event": "library_log", "reason": "some.library"},
    ]


def test_python_warnings_become_json_events_too(capsys: pytest.CaptureFixture[str]) -> None:
    with library_logs_as_json(), warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.warn("client_secret=svc_secret", RuntimeWarning, stacklevel=1)
    err = capsys.readouterr().err
    assert "svc_secret" not in err
    assert [(r["event"], r["reason"]) for r in _records(err)] == [("library_log", "py.warnings")]


def test_library_logging_is_restored_afterwards() -> None:
    root, uvicorn_error = logging.getLogger(), logging.getLogger("uvicorn.error")
    before = (list(root.handlers), root.level, uvicorn_error.level, warnings.showwarning)
    with library_logs_as_json():
        assert len(root.handlers) == len(before[0]) + 1
    assert (list(root.handlers), root.level, uvicorn_error.level, warnings.showwarning) == before


def test_library_logging_is_restored_after_an_error() -> None:
    root = logging.getLogger()
    handlers = list(root.handlers)
    with pytest.raises(RuntimeError), library_logs_as_json():
        raise RuntimeError("boom")
    assert list(root.handlers) == handlers
