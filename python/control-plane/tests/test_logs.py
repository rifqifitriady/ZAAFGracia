from __future__ import annotations

import json

import pytest

from gateway_control.logs import log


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
