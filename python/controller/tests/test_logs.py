from __future__ import annotations

import json

import pytest

from gateway_controller.logs import FIELDS, log


def test_a_log_line_is_one_json_object_with_only_the_given_fields(capsys: pytest.CaptureFixture[str]) -> None:
    log("informer_synced", resource="gateways", objects=3)
    line = capsys.readouterr().err
    assert line.endswith("\n") and line.count("\n") == 1
    record = json.loads(line)
    assert record["event"] == "informer_synced"
    assert record["level"] == "info"
    assert record["resource"] == "gateways"
    assert record["objects"] == 3
    assert record["ts"].endswith("Z")
    assert set(record) == {"ts", "level", "event", "resource", "objects"}


def test_a_field_outside_the_closed_list_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(TypeError, match="log field not allowed: body"):
        log("leaked", body="secret")
    assert capsys.readouterr().err == ""


def test_lists_are_rendered_as_lists_of_strings_and_none_is_dropped(capsys: pytest.CaptureFixture[str]) -> None:
    log("source_health_changed", healthy=False, reasons=["a", 2], name=None)
    record = json.loads(capsys.readouterr().err)
    assert record["healthy"] is False
    assert record["reasons"] == ["a", "2"]
    assert "name" not in record


def test_the_field_list_has_no_free_text_names() -> None:
    forbidden = {"message", "body", "payload", "token", "secret", "pem", "error"}
    assert not forbidden & set(FIELDS)


def test_the_set_and_stream_fields_are_allowed(capsys: pytest.CaptureFixture[str]) -> None:
    log("ledger_allocated", set_id="6f1c1b7e-2f0a-4c55-9d43-0d1f5a3b9e21", epoch=1798070400, generation=7, content_sha256="ab" * 32, error_codes=["EPOCH_STALE"], trigger="nack")
    record = json.loads(capsys.readouterr().err)
    assert (record["epoch"], record["generation"], record["trigger"]) == (1798070400, 7, "nack")
    assert record["error_codes"] == ["EPOCH_STALE"] and record["content_sha256"] == "ab" * 32
