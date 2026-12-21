"""A plugin's `manifest.json`, checked against `python-plugin-v1.schema.json`."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any

from .schema import check_config_schema, validate_document

MAX_MANIFEST_BYTES = 65536
_MAX_POINTER_CHARS = 96


class ManifestError(Exception):
    """The manifest is not valid. The message names a location, never a value."""


@dataclass(frozen=True, slots=True)
class Manifest:
    id: str
    version: str
    config_schema: dict[str, Any]


@cache
def _packaged_schema() -> str:
    return resources.files("gateway_plugin_server").joinpath("schemas/python-plugin-v1.schema.json").read_text("utf-8")


def manifest_schema() -> dict[str, Any]:
    """The packaged copy of `contracts/config/python-plugin-v1.schema.json` (a test keeps
    the two identical)."""
    return json.loads(_packaged_schema())


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _refuse_constant(name: str) -> Any:
    raise ValueError("non-finite number")


def _printable(pointer: str) -> str:
    """The pointer as safe text: an attacker-chosen key is cut short and anything that is
    not printable ASCII is replaced, so an error never carries a long or multi-line value."""
    text = "".join(c if " " < c <= "~" else "?" for c in pointer[:_MAX_POINTER_CHARS])
    return text + "..." if len(pointer) > _MAX_POINTER_CHARS else text


def parse_manifest(data: bytes) -> Manifest:
    if len(data) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"manifest.json is larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        raw = json.loads(data, object_pairs_hook=_no_duplicate_keys, parse_constant=_refuse_constant)
    except (ValueError, RecursionError) as error:
        raise ManifestError("manifest.json is not valid JSON") from error
    bad = validate_document(manifest_schema(), raw)
    if bad is not None:
        raise ManifestError(f"manifest.json does not match python-plugin-v1 at {_printable(bad) or '/'}")
    if not check_config_schema(raw["config_schema"]):
        raise ManifestError("manifest.json config_schema uses an unsupported JSON Schema feature")
    return Manifest(id=raw["id"], version=raw["version"], config_schema=raw["config_schema"])
