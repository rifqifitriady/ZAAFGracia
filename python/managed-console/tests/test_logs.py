from __future__ import annotations

import json

import pytest

from zaaf_console_managed.logs import log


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
