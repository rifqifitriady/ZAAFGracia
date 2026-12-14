from __future__ import annotations

import json
import logging
import warnings

import pytest

from gateway_control.logs import library_logs_as_json, log


def test_one_json_line_with_only_the_given_fields(capsys: pytest.CaptureFixture[str]) -> None:
    log("request", request_id="r-1", status=200, actor=None, duration_ms=1.5)
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["ts"].endswith("Z")
    assert {k: v for k, v in record.items() if k != "ts"} == {
        "level": "info", "event": "request", "request_id": "r-1", "status": 200, "duration_ms": 1.5,
    }


def test_fields_outside_the_allow_list_are_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(TypeError, match="log field not allowed: body"):
        log("request", body='{"document": {}}')
    assert capsys.readouterr().err == ""


# --- library logging (uvicorn, psycopg.pool, ...) as JSON events without the message ------------


def _records(err: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in err.splitlines()]


def test_library_records_become_json_events_and_the_message_is_dropped(capsys: pytest.CaptureFixture[str]) -> None:
    libpq = 'connection to server at "db.internal" (10.9.8.7), port 6543 failed: FATAL:  role "svc_secret" does not exist'
    with library_logs_as_json():
        logging.getLogger("psycopg.pool").warning("error connecting in %r: %s", "gateway-control", libpq)
        logging.getLogger("psycopg.pool").warning("discarding broken connection: %s", "<conn host=db.internal user=svc_secret>")
        logging.getLogger("uvicorn.error").info("Started server process [%d]", 4242)
        logging.getLogger("uvicorn.error").info("Uvicorn running on %s://%s:%d (Press CTRL+C to quit)", "http", "10.9.8.7", 6543)
        logging.getLogger("uvicorn.error").error(OSError("[Errno 48] address already in use 10.9.8.7"))
        try:
            raise ValueError("svc_secret")
        except ValueError:
            logging.getLogger("asyncio").exception("Task exception was never retrieved %s", "svc_secret")
        logging.getLogger("some.library").warning("token=%s", "svc_secret")
        logging.getLogger("psycopg.pool").info("connection given by %r", "gateway-control")  # below WARNING: dropped
    err = capsys.readouterr().err
    for secret in ("db.internal", "10.9.8.7", "6543", "svc_secret", "4242", "Traceback"):
        assert secret not in err
    assert [{k: v for k, v in r.items() if k != "ts"} for r in _records(err)] == [
        {"level": "warn", "event": "database_connect_failed", "reason": "psycopg.pool"},
        {"level": "warn", "event": "database_connection_discarded", "reason": "psycopg.pool"},
        {"level": "info", "event": "server_started", "reason": "uvicorn.error"},
        {"level": "info", "event": "listening", "reason": "uvicorn.error"},
        {"level": "error", "event": "library_log", "reason": "uvicorn.error:OSError"},
        {"level": "error", "event": "library_log", "reason": "asyncio:ValueError"},
        {"level": "warn", "event": "library_log", "reason": "some.library"},
    ]


def test_python_warnings_become_json_events_too(capsys: pytest.CaptureFixture[str]) -> None:
    with library_logs_as_json(), warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.warn("dsn host=db.internal", RuntimeWarning, stacklevel=1)
    err = capsys.readouterr().err
    assert "db.internal" not in err
    assert [(r["event"], r["reason"]) for r in _records(err)] == [("library_log", "py.warnings")]


def test_library_logging_is_restored_afterwards() -> None:
    root, uvicorn_error = logging.getLogger(), logging.getLogger("uvicorn.error")
    before = (list(root.handlers), root.level, uvicorn_error.level, warnings.showwarning)
    with library_logs_as_json():
        assert len(root.handlers) == len(before[0]) + 1
    assert (list(root.handlers), root.level, uvicorn_error.level, warnings.showwarning) == before


def test_distributor_fields_and_code_lists(capsys: pytest.CaptureFixture[str]) -> None:
    log("apply_result", level="warn", node_id="edge-1", snapshot_id="s/1/2", status="nack", error_codes=["A", "B"])
    record = json.loads(capsys.readouterr().err)
    assert (record["node_id"], record["status"], record["error_codes"]) == ("edge-1", "nack", ["A", "B"])
