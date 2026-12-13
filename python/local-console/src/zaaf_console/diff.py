"""Structured JSON-pointer diff between the base configuration and the draft."""

from __future__ import annotations

from typing import Any


def escape(token: str) -> str:
    """RFC 6901 escaping of one pointer token."""
    return token.replace("~", "~0").replace("/", "~1")


def diff(base: Any, draft: Any, pointer: str = "") -> list[dict[str, Any]]:
    """Changes from `base` to `draft`. Objects are compared by key, arrays by index."""
    if isinstance(base, dict) and isinstance(draft, dict):
        changes: list[dict[str, Any]] = []
        for key in sorted(base.keys() | draft.keys()):
            child = f"{pointer}/{escape(key)}"
            if key not in draft:
                changes.append({"op": "remove", "pointer": child, "before": base[key]})
            elif key not in base:
                changes.append({"op": "add", "pointer": child, "after": draft[key]})
            else:
                changes.extend(diff(base[key], draft[key], child))
        return changes
    if isinstance(base, list) and isinstance(draft, list):
        changes = []
        for index in range(max(len(base), len(draft))):
            child = f"{pointer}/{index}"
            if index >= len(draft):
                changes.append({"op": "remove", "pointer": child, "before": base[index]})
            elif index >= len(base):
                changes.append({"op": "add", "pointer": child, "after": draft[index]})
            else:
                changes.extend(diff(base[index], draft[index], child))
        return changes
    if type(base) is type(draft) and base == draft:
        return []
    return [{"op": "replace", "pointer": pointer, "before": base, "after": draft}]
