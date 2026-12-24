"""The two JSON Schema helpers (C4 spec section 14)."""

from __future__ import annotations

import pytest

from gateway_plugin_server.schema import check_config_schema, validate_document


def test_the_subset_accepts_what_the_gateway_accepts() -> None:
    assert check_config_schema({})
    assert check_config_schema(
        {
            "type": "object",
            "title": "t",
            "properties": {
                "n": {"type": "integer", "minimum": 0, "maximum": 3},
                "l": {"type": "array", "items": {"enum": [1]}, "maxItems": 2},
            },
            "required": ["n"],
            "additionalProperties": False,
        }
    )
    deep: dict = {}
    node = deep
    for _ in range(17):
        node["properties"] = {"a": {}}
        node = node["properties"]["a"]
    assert not check_config_schema(deep)


def test_the_depth_limit_is_sixteen_levels() -> None:
    def nested(levels: int) -> dict:
        schema: dict = {}
        for _ in range(levels):
            schema = {"items": schema}
        return schema

    assert check_config_schema(nested(16))
    assert not check_config_schema(nested(17))


@pytest.mark.parametrize(
    "schema",
    [
        {"oneOf": []},
        {"type": "null"},
        {"type": ["string"]},
        {"properties": {"a": {"pattern": "x"}}},
        {"properties": {"a": 1}},
        {"properties": []},
        {"items": []},
        {"required": [1]},
        {"additionalProperties": {}},
        {"minLength": -1},
        {"minLength": True},
        {"minLength": 1.5},
        {"maxItems": 2**64},
        {"minimum": "1"},
        {"minimum": True},
        {"enum": []},
        {"title": 1},
        [],
        None,
    ],
)
def test_the_subset_refuses_what_the_gateway_refuses(schema: object) -> None:
    assert not check_config_schema(schema)


def test_the_document_validator_fails_loudly_on_a_keyword_it_does_not_know() -> None:
    with pytest.raises(NotImplementedError):
        validate_document({"oneOf": []}, 1)
    assert validate_document({"type": "integer"}, True) == ""


def test_the_validator_names_the_first_mismatch() -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"type": "array", "items": {"const": "x"}, "uniqueItems": True}},
        "required": ["a"],
        "additionalProperties": False,
    }
    assert validate_document(schema, {"a": ["x"]}) is None
    assert validate_document(schema, []) == ""
    assert validate_document(schema, {}) == "/a"
    assert validate_document(schema, {"a": ["x", "y"]}) == "/a/1"
    assert validate_document(schema, {"a": ["x"], "b": 1}) == "/b"


def test_a_pointer_token_is_escaped() -> None:
    schema = {"type": "object", "additionalProperties": False}
    assert validate_document(schema, {"a/b~c": 1}) == "/a~1b~0c"


def test_a_pattern_does_not_match_before_a_trailing_newline() -> None:
    schema = {"type": "string", "pattern": "^[a-z]+$"}
    assert validate_document(schema, "abc") is None
    assert validate_document(schema, "abc\n") == ""
