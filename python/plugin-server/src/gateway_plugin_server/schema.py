"""The two small JSON Schema tools the loader needs, without a dependency.

`validate_document` checks a decoded manifest against `python-plugin-v1.schema.json`
(it knows only the keywords that file uses and fails loudly on any other, so the
schema cannot change without this module noticing). `check_config_schema` checks that
a plugin's `config_schema` stays inside the subset the gateway understands, the same
rules as `crates/gateway-lua/src/schema.rs`.
"""

from __future__ import annotations

import re
from typing import Any

MAX_SCHEMA_DEPTH = 16
_MAX_U64 = 2**64 - 1
_ANNOTATIONS = {"$schema", "$id", "$comment", "title", "description"}
_JSON_TYPES = ("object", "string", "integer", "number", "boolean", "array")


def _is_type(value: Any, name: str) -> bool:
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    raise NotImplementedError(f"JSON type {name!r}")


def _token(name: str) -> str:
    """One JSON pointer reference token (RFC 6901)."""
    return name.replace("~", "~0").replace("/", "~1")


def _matches(pattern: str, value: str) -> bool:
    # `$` in Python also matches before a trailing newline; the gateway's regex engine
    # does not, so an anchored pattern is made to end at the true end of the string.
    if pattern.endswith("$") and not pattern.endswith("\\$"):
        pattern = pattern[:-1] + r"\Z"
    return re.search(pattern, value) is not None


def validate_document(schema: dict[str, Any], value: Any, pointer: str = "") -> str | None:
    """None when `value` satisfies `schema`, else the JSON pointer of the first mismatch
    (`""` for the root). Raises `NotImplementedError` for a keyword it does not know."""
    for key, rule in schema.items():
        if key in _ANNOTATIONS:
            continue
        if key == "type":
            if not _is_type(value, rule):
                return pointer
        elif key == "const":
            if value != rule or type(value) is not type(rule):
                return pointer
        elif key == "pattern":
            if not isinstance(value, str) or not _matches(rule, value):
                return pointer
        elif key in ("minItems", "maxItems"):
            if isinstance(value, list) and (len(value) < rule if key == "minItems" else len(value) > rule):
                return pointer
        elif key == "uniqueItems":
            if rule and isinstance(value, list):
                seen: list[Any] = []
                for item in value:
                    if item in seen:
                        return pointer
                    seen.append(item)
        elif key == "items":
            if isinstance(value, list):
                for index, item in enumerate(value):
                    bad = validate_document(rule, item, f"{pointer}/{index}")
                    if bad is not None:
                        return bad
        elif key == "properties":
            if isinstance(value, dict):
                for name, sub in rule.items():
                    if name in value:
                        bad = validate_document(sub, value[name], f"{pointer}/{_token(name)}")
                        if bad is not None:
                            return bad
        elif key == "required":
            if isinstance(value, dict):
                for name in rule:
                    if name not in value:
                        return f"{pointer}/{_token(name)}"
        elif key == "additionalProperties":
            if rule is False and isinstance(value, dict):
                for name in value:
                    if name not in schema.get("properties", {}):
                        return f"{pointer}/{_token(name)}"
            elif rule is not False:
                raise NotImplementedError("additionalProperties other than false")
        else:
            raise NotImplementedError(f"JSON Schema keyword {key!r}")
    return None


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_U64


def check_config_schema(schema: Any, depth: int = 0) -> bool:
    """True when `schema` uses only what the gateway can check: `type`, `properties`,
    `required`, `additionalProperties` (boolean), `minLength`, `maxLength`, `minimum`,
    `maximum`, `enum`, `items`, `minItems`, `maxItems` and the annotations `title`,
    `description` and `$comment`, at most 16 levels deep."""
    if not isinstance(schema, dict) or depth > MAX_SCHEMA_DEPTH:
        return False
    for key, value in schema.items():
        if key == "type":
            ok = isinstance(value, str) and value in _JSON_TYPES
        elif key == "properties":
            ok = isinstance(value, dict) and all(check_config_schema(sub, depth + 1) for sub in value.values())
        elif key == "items":
            ok = check_config_schema(value, depth + 1)
        elif key == "required":
            ok = isinstance(value, list) and all(isinstance(item, str) for item in value)
        elif key == "additionalProperties":
            ok = isinstance(value, bool)
        elif key in ("minLength", "maxLength", "minItems", "maxItems"):
            ok = _count(value)
        elif key in ("minimum", "maximum"):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif key == "enum":
            ok = isinstance(value, list) and len(value) > 0
        elif key in ("title", "description", "$comment"):
            ok = isinstance(value, str)
        else:
            ok = False
        if not ok:
            return False
    return True
