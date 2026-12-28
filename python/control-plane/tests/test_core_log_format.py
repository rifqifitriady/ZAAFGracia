"""The core writes the log lines the control plane wrote before the extraction: the same fields in the
same order, so nothing that reads the log can tell which of the two wrote a line."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest

from gateway_control import logs as host_logs
from gateway_distributor import logs as core_logs

SAMPLE: dict[str, Any] = {
    "set_id": UUID(int=1),
    "code": "node_closed",
    "reason": "secret_revoked",
    "node_id": "edge-1",
    "serial": "ab12",
    "peer": "ipv4:127.0.0.1:1",
    "snapshot_id": "set/1/2",
    "status": "nack",
    "error_codes": ["RELOAD_BUSY", "NOT_READY"],
    "port": 8471,
    "secret_id": "edge-key",
    "secret_version": 3,
}


def line_of(write: Callable[..., None], capsys: pytest.CaptureFixture[str]) -> str:
    write("probe", level="warn", **SAMPLE)
    return re.sub(r'"ts":"[^"]*"', '"ts":"-"', capsys.readouterr().err)


def test_the_fields_of_the_core_are_fields_of_the_control_plane_in_the_same_order() -> None:
    assert [name for name in host_logs.FIELDS if name in core_logs.FIELDS] == list(core_logs.FIELDS)


def test_both_writers_print_the_same_line_for_the_same_event(capsys: pytest.CaptureFixture[str]) -> None:
    assert set(SAMPLE) == set(core_logs.FIELDS), "the sample uses every field of the core"
    assert line_of(core_logs.log, capsys) == line_of(host_logs.log, capsys)
