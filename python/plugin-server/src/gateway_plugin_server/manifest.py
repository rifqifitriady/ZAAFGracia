"""A plugin's `manifest.json`, checked against `python-plugin-v1.schema.json`."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any

from .schema import check_config_schema, validate_document
from .strict_json import JSONDocumentError, fits_gateway_parser, loads_strict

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


def _printable(pointer: str) -> str:
    """The pointer as safe text: an attacker-chosen key is cut short and anything that is
    not printable ASCII is replaced, so an error never carries a long or multi-line value."""
    text = "".join(c if " " <= c <= "~" else "?" for c in pointer[:_MAX_POINTER_CHARS])
    return text + "..." if len(pointer) > _MAX_POINTER_CHARS else text


def parse_manifest(data: bytes) -> Manifest:
    if len(data) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"manifest.json is larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        raw = loads_strict(data)
    except JSONDocumentError as error:
        raise ManifestError("manifest.json is not valid JSON") from error
    bad = validate_document(manifest_schema(), raw)
    if bad is not None:
        raise ManifestError(f"manifest.json does not match python-plugin-v1 at {_printable(bad) or '/'}")
    if not check_config_schema(raw["config_schema"]):
        raise ManifestError("manifest.json config_schema uses an unsupported JSON Schema feature")
    if not fits_gateway_parser(raw["config_schema"]):
        raise ManifestError("manifest.json config_schema holds a number out of range or nests too deeply")
    return Manifest(id=raw["id"], version=raw["version"], config_schema=raw["config_schema"])
