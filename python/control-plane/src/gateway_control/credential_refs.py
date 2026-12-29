"""The key sets a configuration document declares (`spec.credential_sets`, E2 spec 11.1) and the publish-time check
that each exists in the deployment set with the kind it declares (`UNKNOWN_REFERENCE`). Never raises on the
shape of a document: one of an unexpected shape declares nothing (the node's own check stays the last word)."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from gateway_control.problems import Problem
from gateway_control.store import credentials as store
from gateway_control.store.pool import Connection


def declared_key_sets(document: Any) -> list[tuple[str, str, str]]:
    """`(id, kind, JSON pointer)` of each declaration in document order. `document` is the parsed document or its bytes."""
    if isinstance(document, (bytes, bytearray, memoryview, str)):
        try:
            document = json.loads(bytes(document) if not isinstance(document, str) else document)
        except ValueError:
            return []
    spec = document.get("spec") if isinstance(document, dict) else None
    declared = spec.get("credential_sets") if isinstance(spec, dict) else None
    found: list[tuple[str, str, str]] = []
    if isinstance(declared, list):
        for index, item in enumerate(declared):
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                kind = item.get("kind")
                found.append((item["id"], kind if isinstance(kind, str) else "api_key", f"/spec/credential_sets/{index}"))
    return found


async def check_key_sets(conn: Connection, set_id: UUID, document: bytes) -> None:
    """422 `credential_set_unknown`, one error per declaration whose id is no live key set of this deployment set or
    whose kind differs. Run in the publish and rollback transactions, which hold the set lock; a key set that is
    deleted afterwards is refused by the delete itself (it is declared by the newest revision)."""
    declared = declared_key_sets(document)
    if not declared:
        return
    known = {row.id: row.kind for row in await store.list_key_sets(conn, set_id)}
    errors = [
        {
            "code": "UNKNOWN_REFERENCE",
            "pointer": pointer,
            "message": "no key set with this id and kind exists in this deployment set",
        }
        for key_set, kind, pointer in declared
        if known.get(key_set) != kind
    ]
    if errors:
        raise Problem(422, "credential_set_unknown", "A declared key set does not exist.", errors=errors)
