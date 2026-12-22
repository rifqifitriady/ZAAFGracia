"""One strict JSON reader for the files this server loads (its configuration and the
plugin manifests), so both refuse the same things the gateway's own parser refuses."""

from __future__ import annotations

import json
from typing import Any


class JSONDocumentError(ValueError):
    """The bytes are not an acceptable JSON document. The message never holds a value."""


class DuplicateKeyError(JSONDocumentError):
    """An object holds the same key twice."""


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError("duplicate key")
        result[key] = value
    return result


def _refuse_constant(name: str) -> Any:
    raise JSONDocumentError("non-finite number")


def loads_strict(data: bytes) -> Any:
    """Decodes UTF-8 only (a byte order mark and UTF-16/32 are refused, as serde_json does),
    refuses a duplicate key and NaN/Infinity, and turns every failure, a RecursionError
    from a deeply nested document included, into a `JSONDocumentError`."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise JSONDocumentError("not UTF-8") from None
    if text.startswith("\ufeff"):
        raise JSONDocumentError("byte order mark")
    try:
        return json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_refuse_constant)
    except JSONDocumentError:
        raise
    except (ValueError, RecursionError):
        raise JSONDocumentError("not valid JSON") from None
