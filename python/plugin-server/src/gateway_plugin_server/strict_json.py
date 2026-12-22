"""One strict JSON reader for the files this server loads (its configuration and the
plugin manifests), so both refuse the same things the gateway's own parser refuses."""

from __future__ import annotations

import json
import math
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


# serde_json starts with 128 remaining levels and fails when the count reaches 0, so the
# gateway's parser reads a document that nests arrays and objects at most 127 deep.
MAX_GATEWAY_NESTING = 127


def fits_gateway_parser(value: Any, max_depth: int = MAX_GATEWAY_NESTING) -> bool:
    """True when the gateway's JSON parser (serde_json) can read `value` once it is
    written out: nesting within `max_depth` (the value itself counts as one level when it
    is an array or an object) and every number representable as a finite 64-bit float. A
    Python float that is NaN or infinite, or an integer too large for a float, is not."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            if depth > max_depth:
                return False
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in children)
        elif isinstance(item, float):
            if not math.isfinite(item):
                return False
        elif isinstance(item, int) and not isinstance(item, bool):
            try:
                float(item)
            except OverflowError:
                return False
    return True
