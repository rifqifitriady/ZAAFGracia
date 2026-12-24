"""The manifest contract (C4 spec section 14)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from gateway_plugin_server.manifest import MAX_MANIFEST_BYTES, Manifest, ManifestError, manifest_schema, parse_manifest

REPO = Path(__file__).resolve().parents[3]
CONTRACT = REPO / "contracts/config/python-plugin-v1.schema.json"
PACKAGED = REPO / "python/plugin-server/src/gateway_plugin_server/schemas/python-plugin-v1.schema.json"
GOOD = {
    "id": "add-header",
    "version": "0.1.0",
    "sdk_version": "gateway.python/v1",
    "entrypoint": "plugin.py",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "config_schema": {"type": "object", "properties": {"value": {"type": "string", "minLength": 1}}, "required": ["value"]},
}


def encode(document: object) -> bytes:
    return json.dumps(document).encode()


def test_the_packaged_schema_is_the_contract_file() -> None:
    assert PACKAGED.read_bytes() == CONTRACT.read_bytes()
    assert manifest_schema() == json.loads(CONTRACT.read_text("utf-8"))


def test_the_contract_differs_from_the_lua_one_only_where_intended() -> None:
    lua = json.loads((REPO / "contracts/config/lua-plugin-v1.schema.json").read_text("utf-8"))
    python = manifest_schema()
    assert python["properties"]["sdk_version"] == {"const": "gateway.python/v1"}
    assert python["properties"]["entrypoint"] == {"const": "plugin.py"}
    assert "limits" not in python["properties"]
    assert "limits" not in python["required"]
    for key in ("id", "hooks", "capabilities", "config_schema"):
        assert python["properties"][key] == lua["properties"][key]
    # The Lua loader's is_semver allows at most 9 digits per part; the schema now says so too.
    assert python["properties"]["version"]["pattern"] == r"^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$"
    assert python["additionalProperties"] is False


def test_a_good_manifest_is_accepted() -> None:
    manifest = parse_manifest(encode(GOOD))
    assert manifest == Manifest("add-header", "0.1.0", GOOD["config_schema"])


@pytest.mark.parametrize(
    ("change", "pointer"),
    [
        (lambda m: m.pop("id"), "/id"),
        (lambda m: m.update(id="Bad_Id"), "/id"),
        (lambda m: m.update(id="abc\n"), "/id"),
        (lambda m: m.update(id="a" * 64), "/id"),
        (lambda m: m.update(version="1.0"), "/version"),
        (lambda m: m.update(version="1.0.0\n"), "/version"),
        (lambda m: m.update(sdk_version="gateway.lua/v1"), "/sdk_version"),
        (lambda m: m.update(entrypoint="main.py"), "/entrypoint"),
        (lambda m: m.update(hooks=[]), "/hooks"),
        (lambda m: m.update(hooks=["before_upstream", "before_upstream"]), "/hooks"),
        (lambda m: m.update(hooks=["after_response"]), "/hooks/0"),
        (lambda m: m.update(capabilities=["network"]), "/capabilities/0"),
        (lambda m: m.update(limits={}), "/limits"),
        (lambda m: m.update(config_schema=[]), "/config_schema"),
        (lambda m: m.pop("config_schema"), "/config_schema"),
    ],
)
def test_a_manifest_that_breaks_the_schema_names_the_location(change, pointer: str) -> None:
    document = copy.deepcopy(GOOD)
    change(document)
    with pytest.raises(ManifestError, match=f"at {pointer}$"):
        parse_manifest(encode(document))


@pytest.mark.parametrize("version", ["999999999.999999999.999999999", "0.0.0", "1.2.3"])
def test_a_version_part_of_up_to_nine_digits_is_accepted(version: str) -> None:
    document = copy.deepcopy(GOOD)
    document["version"] = version
    assert parse_manifest(encode(document)).version == version


@pytest.mark.parametrize("version", ["1000000000.0.0", "0.1000000000.0", "0.0.1000000000", "1..2", ".1.2", "1.2.3.4"])
def test_a_version_part_of_ten_digits_or_a_bad_shape_is_refused(version: str) -> None:
    document = copy.deepcopy(GOOD)
    document["version"] = version
    with pytest.raises(ManifestError, match="at /version$"):
        parse_manifest(encode(document))


def test_a_manifest_that_is_not_an_object_is_refused_at_the_root() -> None:
    with pytest.raises(ManifestError, match="at /$"):
        parse_manifest(b"[]")


def test_a_manifest_that_is_not_json_or_too_large_is_refused() -> None:
    with pytest.raises(ManifestError, match="not valid JSON"):
        parse_manifest(b"{")
    with pytest.raises(ManifestError, match="larger than"):
        parse_manifest(b" " * (MAX_MANIFEST_BYTES + 1))
    assert MAX_MANIFEST_BYTES == 65536


def test_the_size_limit_is_inclusive() -> None:
    padded = encode(GOOD) + b" " * (MAX_MANIFEST_BYTES - len(encode(GOOD)))
    assert len(padded) == MAX_MANIFEST_BYTES
    assert parse_manifest(padded).id == "add-header"


def test_bytes_that_are_not_text_or_too_deep_are_refused_as_not_json() -> None:
    for data in (b"\xff\xfe\x00", b"[" * 60000):
        with pytest.raises(ManifestError, match="not valid JSON"):
            parse_manifest(data)


def test_a_recursion_error_inside_the_json_parser_is_not_valid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> object:
        raise RecursionError

    monkeypatch.setattr(json, "loads", boom)
    with pytest.raises(ManifestError, match="not valid JSON"):
        parse_manifest(b"{}")


@pytest.mark.parametrize(
    "prefix",
    [b"\xef\xbb\xbf"],
)
def test_a_utf8_byte_order_mark_is_refused(prefix: bytes) -> None:
    with pytest.raises(ManifestError, match="not valid JSON"):
        parse_manifest(prefix + encode(GOOD))


def test_utf16_and_utf32_text_are_refused() -> None:
    for codec in ("utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le"):
        with pytest.raises(ManifestError, match="not valid JSON"):
            parse_manifest(json.dumps(GOOD).encode(codec))


def test_a_duplicate_key_or_a_non_finite_number_is_refused() -> None:
    text = encode(GOOD).decode()
    with pytest.raises(ManifestError, match="not valid JSON"):
        parse_manifest(text.replace('"id": "add-header"', '"id": "add-header", "id": "other"').encode())
    with pytest.raises(ManifestError, match="not valid JSON"):
        parse_manifest(text.replace('"minLength": 1', '"minLength": NaN').encode())
    with pytest.raises(ManifestError, match="not valid JSON"):
        parse_manifest(text.replace('"minLength": 1', '"minimum": Infinity').encode())


def test_the_error_never_echoes_a_long_or_odd_key() -> None:
    document = copy.deepcopy(GOOD)
    document["k" * 5000 + "\n"] = 1
    with pytest.raises(ManifestError) as caught:
        parse_manifest(encode(document))
    message = str(caught.value)
    assert len(message) < 300
    assert "\n" not in message


def test_a_config_schema_outside_the_subset_is_refused() -> None:
    for schema in ({"oneOf": []}, {"type": "null"}, {"properties": {"a": {"pattern": "x"}}}, {"additionalProperties": {}}):
        document = copy.deepcopy(GOOD)
        document["config_schema"] = schema
        with pytest.raises(ManifestError, match="unsupported JSON Schema feature"):
            parse_manifest(encode(document))


def nested_enum_schema(depth: int) -> dict:
    """A config_schema whose own nesting depth (the schema object counts as 1) is `depth`."""
    member: object = 1
    for _ in range(depth - 2):
        member = [member]
    return {"enum": [member]} if depth > 2 else {"enum": [1]}


def depth_of(value: object) -> int:
    if isinstance(value, dict):
        return 1 + max((depth_of(v) for v in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((depth_of(v) for v in value), default=0)
    return 0


def test_the_nesting_helper_builds_the_depth_it_claims() -> None:
    assert depth_of(nested_enum_schema(127)) == 127
    assert depth_of(nested_enum_schema(128)) == 128


def test_nesting_up_to_the_gateway_parser_limit_is_accepted_and_one_more_is_refused() -> None:
    # serde_json starts with 128 remaining levels and fails when the count reaches 0, so a
    # document can nest 127 arrays or objects deep; the gateway parses config_schema alone.
    document = copy.deepcopy(GOOD)
    document["config_schema"] = nested_enum_schema(127)
    assert parse_manifest(encode(document)).config_schema == document["config_schema"]
    document["config_schema"] = nested_enum_schema(128)
    with pytest.raises(ManifestError, match="out of range or nests too deeply$"):
        parse_manifest(encode(document))


@pytest.mark.parametrize(
    "schema_text",
    [
        '{"minimum": 1e400}',
        '{"maximum": -1e400}',
        '{"enum": [1e400]}',
        '{"enum": [[1, {"a": -1e999}]]}',
        '{"enum": [' + "9" * 400 + "]}",
        '{"enum": [-' + "9" * 400 + "]}",
        '{"minimum": ' + "9" * 400 + "}",
    ],
)
def test_a_number_the_gateway_parser_cannot_read_is_refused(schema_text: str) -> None:
    text = json.dumps(GOOD).replace(json.dumps(GOOD["config_schema"]), schema_text)
    assert schema_text in text
    with pytest.raises(ManifestError, match="out of range or nests too deeply$"):
        parse_manifest(text.encode())


def test_numbers_inside_the_range_are_accepted() -> None:
    text = json.dumps(GOOD).replace(json.dumps(GOOD["config_schema"]), '{"minimum": 1e300, "enum": [-1.5, 18446744073709551615, 0]}')
    assert parse_manifest(text.encode()).config_schema["minimum"] == 1e300


def test_a_space_in_a_key_is_shown_as_a_space() -> None:
    document = copy.deepcopy(GOOD)
    document["a key"] = 1
    with pytest.raises(ManifestError, match=r"at /a key$"):
        parse_manifest(encode(document))
