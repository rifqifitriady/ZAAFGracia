"""The strict JSON reader and the check that a value fits the gateway's parser."""

from __future__ import annotations

import math

import pytest

from gateway_plugin_server.strict_json import DuplicateKeyError, JSONDocumentError, fits_gateway_parser, loads_strict


def test_a_plain_document_is_read() -> None:
    assert loads_strict(b'{"a": [1, 2.5, "x", null, true]}') == {"a": [1, 2.5, "x", None, True]}


def test_a_duplicate_key_has_its_own_error_type_at_any_depth() -> None:
    with pytest.raises(DuplicateKeyError):
        loads_strict(b'{"a": {"b": 1, "b": 2}}')
    with pytest.raises(JSONDocumentError) as caught:
        loads_strict(b"{")
    assert not isinstance(caught.value, DuplicateKeyError)


@pytest.mark.parametrize("data", [b"NaN", b"[Infinity]", b"-Infinity", b"\xef\xbb\xbf{}", b"\xff\xfe{\x00}\x00", b"\xc3\x28"])
def test_what_the_gateway_parser_refuses_is_refused(data: bytes) -> None:
    with pytest.raises(JSONDocumentError):
        loads_strict(data)


def test_a_value_the_gateway_parser_can_read_fits() -> None:
    assert fits_gateway_parser({"a": [1, -2.5, 10**300, "x", None, True]})
    assert fits_gateway_parser(5)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, 10**400, [{"a": [math.nan]}]])
def test_a_value_the_gateway_parser_cannot_read_does_not_fit(value: object) -> None:
    assert not fits_gateway_parser(value)


def test_the_nesting_limit_counts_each_array_and_object() -> None:
    def nest(levels: int) -> object:
        value: object = 1
        for _ in range(levels):
            value = [value]
        return value

    assert fits_gateway_parser(nest(127))
    assert not fits_gateway_parser(nest(128))
    assert fits_gateway_parser(nest(3), max_depth=3)
    assert not fits_gateway_parser(nest(4), max_depth=3)
