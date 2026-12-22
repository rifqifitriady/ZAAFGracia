"""The server configuration and the server-side limits (C4 spec sections 6.1 and 14)."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

from gateway_plugin_server.config import MAX_CONFIG_BYTES, ConfigError, ServerConfig, load_config, parse_config
from gateway_plugin_server.limits import MAX_CALL_SECONDS, call_budget, grpc_options

MINIMAL = {"socket_path": "/run/gateway-plugin/enrich.sock", "plugin_dir": "/opt/plugins"}


def test_the_defaults_are_the_gateway_defaults() -> None:
    assert parse_config(MINIMAL) == ServerConfig(
        socket_path="/run/gateway-plugin/enrich.sock",
        plugin_dir="/opt/plugins",
        max_in_flight=64,
        max_request_bytes=32768,
        max_response_bytes=16384,
    )


def test_every_field_can_be_set_inside_its_bounds() -> None:
    config = parse_config({**MINIMAL, "max_in_flight": 1024, "max_request_bytes": 1024, "max_response_bytes": 1048576})
    assert (config.max_in_flight, config.max_request_bytes, config.max_response_bytes) == (1024, 1024, 1048576)


@pytest.mark.parametrize(
    "change",
    [
        {"socket_path": "relative.sock"},
        {"socket_path": "/" + "a" * 100},
        {"socket_path": "/run/a\0b"},
        {"socket_path": 7},
        {"plugin_dir": "plugins"},
        {"max_in_flight": 0},
        {"max_in_flight": 1025},
        {"max_in_flight": True},
        {"max_in_flight": "64"},
        {"max_request_bytes": 1023},
        {"max_request_bytes": 1048577},
        {"max_response_bytes": 255},
        {"unknown": 1},
    ],
)
def test_a_value_outside_the_bounds_is_refused(change: dict) -> None:
    with pytest.raises(ConfigError):
        parse_config({**MINIMAL, **change})


def test_missing_required_fields_and_non_objects_are_refused() -> None:
    for raw in ([], "x", {}, {"socket_path": "/a.sock"}, {"plugin_dir": "/p"}):
        with pytest.raises(ConfigError):
            parse_config(raw)


def test_a_file_is_read_and_its_problems_are_reported_without_values(tmp_path: Path) -> None:
    path = tmp_path / "server.json"
    path.write_text(json.dumps(MINIMAL))
    assert load_config(path).plugin_dir == "/opt/plugins"
    path.write_text("{")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(path)
    path.write_text(" " * 70000)
    with pytest.raises(ConfigError, match="larger than"):
        load_config(path)
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "missing.json")


def test_the_call_budget_is_the_smallest_known_bound() -> None:
    assert call_budget(0, None) == MAX_CALL_SECONDS
    assert call_budget(20, None) == 0.02
    assert call_budget(20, 0.5) == 0.02
    assert call_budget(500, 0.01) == 0.01
    assert call_budget(5000, None) == MAX_CALL_SECONDS
    assert call_budget(20, -1.0) == 0.0


def test_the_grpc_options_carry_the_message_limits() -> None:
    options = dict(grpc_options(ServerConfig("/a.sock", "/p", max_request_bytes=2048, max_response_bytes=512)))
    assert options["grpc.max_receive_message_length"] == 2048
    assert options["grpc.max_send_message_length"] >= 1 << 20  # a Describe answer must fit
    assert options["grpc.so_reuseport"] == 0


def test_a_duplicate_key_in_the_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "server.json"
    path.write_text('{"socket_path": "/a.sock", "plugin_dir": "/p", "plugin_dir": "/q"}')
    with pytest.raises(ConfigError, match="duplicate"):
        load_config(path)


def test_a_very_deeply_nested_file_is_refused_as_not_valid_json(tmp_path: Path) -> None:
    path = tmp_path / "server.json"
    path.write_text("[" * 60000)
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(path)


def test_a_file_nested_past_the_interpreter_recursion_limit_is_a_config_error(tmp_path: Path) -> None:
    depth = sys.getrecursionlimit() + 200
    assert depth * 2 < MAX_CONFIG_BYTES
    path = tmp_path / "server.json"
    path.write_text("[" * depth + "]" * depth)
    with pytest.raises(ConfigError):  # whichever way this interpreter's parser treats the nesting
        load_config(path)


def test_a_recursion_error_inside_the_json_parser_is_a_config_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Some interpreters (the 3.12 used in CI among them) raise RecursionError from the parser
    # where others raise a JSON error; force it so the test does not depend on the version.
    def boom(*args: object, **kwargs: object) -> object:
        raise RecursionError

    path = tmp_path / "server.json"
    path.write_text("{}")
    monkeypatch.setattr(json, "loads", boom)
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(path)


@pytest.mark.parametrize("prefix", [b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff", b"\xff\xfe\x00\x00"])
def test_a_byte_order_mark_is_refused(tmp_path: Path, prefix: bytes) -> None:
    path = tmp_path / "server.json"
    path.write_bytes(prefix + json.dumps(MINIMAL).encode("utf-16" if prefix[:1] in (b"\xff", b"\xfe") else "utf-8"))
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(path)


def test_utf16_text_without_a_mark_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "server.json"
    path.write_bytes(json.dumps(MINIMAL).encode("utf-16-le"))
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(path)


def test_an_unknown_key_is_not_echoed_without_a_bound() -> None:
    with pytest.raises(ConfigError) as caught:
        parse_config({**MINIMAL, "k" * 5000: 1})
    assert len(str(caught.value)) < 200
    assert "unknown configuration key" in str(caught.value)
    with pytest.raises(ConfigError) as short:
        parse_config({**MINIMAL, "extra": 1})
    assert "'extra'" in str(short.value)


def test_a_path_that_cannot_be_encoded_or_holds_a_nul_is_a_config_error(tmp_path: Path) -> None:
    for key in ("socket_path", "plugin_dir"):
        with pytest.raises(ConfigError):
            parse_config({**MINIMAL, key: "/run/\ud800.sock"})
    with pytest.raises(ConfigError):
        load_config("/run/a\0b.json")
    with pytest.raises(ConfigError):
        load_config("/run/\ud800.json")
    path = tmp_path / "server.json"
    path.write_text('{"socket_path": "/a\\ud800.sock", "plugin_dir": "/p"}')
    with pytest.raises(ConfigError):
        load_config(path)


def test_the_bounds_are_inclusive_at_both_ends() -> None:
    config = parse_config({**MINIMAL, "max_in_flight": 1, "max_response_bytes": 256})
    assert (config.max_in_flight, config.max_response_bytes) == (1, 256)
    with pytest.raises(ConfigError):
        parse_config({**MINIMAL, "max_response_bytes": 1048577})


def test_the_socket_path_limit_counts_bytes_not_characters() -> None:
    assert parse_config({**MINIMAL, "socket_path": "/" + "a" * 99}).socket_path == "/" + "a" * 99
    # 1 + 50 two-byte characters + 1 one-byte = 102 bytes in 52 characters.
    with pytest.raises(ConfigError):
        parse_config({**MINIMAL, "socket_path": "/" + "\u00e9" * 50 + "a"})
    # 1 + 49 two-byte characters + 1 one-byte = 100 bytes exactly.
    assert parse_config({**MINIMAL, "socket_path": "/" + "\u00e9" * 49 + "a"})


@pytest.mark.parametrize("key", ["max_in_flight", "max_request_bytes", "max_response_bytes"])
@pytest.mark.parametrize("value", [64.0, 1e3, None])
def test_an_integer_field_refuses_a_float_or_null(key: str, value: object) -> None:
    with pytest.raises(ConfigError):
        parse_config({**MINIMAL, key: value})


def test_the_call_budget_survives_odd_gRPC_remainders() -> None:
    assert 0.0 <= call_budget(0, math.nan) <= MAX_CALL_SECONDS
    assert call_budget(0, math.inf) == MAX_CALL_SECONDS
    assert call_budget(-5, None) == MAX_CALL_SECONDS  # a negative value counts as not set
