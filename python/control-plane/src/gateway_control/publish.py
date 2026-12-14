"""Drafts (spec §7): one per set; `PUT .../draft` is a compare-and-set on the draft version, and the
document is stored as the canonical bytes that are later validated, hashed and published."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from gateway_control.audit import audited, write
from gateway_control.problems import Problem, parse_if_match, read_json
from gateway_control.rbac import SetAccess, set_access
from gateway_control.services import get_services
from gateway_control.store import drafts as drafts_store
from gateway_control.store import validations as validations_store
from gateway_control.store.drafts import MAX_DOCUMENT_BYTES, canonical_bytes, sha256_hex
from gateway_control.store.pool import utc_iso

router = APIRouter(prefix="/api/v1")


class DraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: dict[str, Any]


def validation_json(validation: validations_store.Validation) -> dict[str, Any]:
    return {
        "valid": validation.valid,
        "validation_scope": "static",
        "errors": validation.errors,
        "checked_at": utc_iso(validation.checked_at),
    }


def _canonical(document: dict[str, Any]) -> bytes:
    try:
        data = canonical_bytes(document)
    except ValueError:
        raise Problem(422, "request_invalid", "The request body is not valid.",
                      errors=[{"code": "number_invalid", "pointer": "/document", "message": "the document must not contain NaN, infinity, huge numbers or text that is not Unicode"}]) from None
    if len(data) > MAX_DOCUMENT_BYTES:
        raise Problem(413, "document_too_large", "The document is larger than 4 MiB.")
    return data


def _if_match(request: Request) -> str | None:
    """Repeated If-Match headers are one list (RFC 9110 §5.3), which parse_if_match refuses."""
    values = request.headers.getlist("if-match")
    return ", ".join(values) if values else None


@router.get("/deployment-sets/{set_id}/draft")
async def get_draft(request: Request, access: SetAccess = Depends(set_access("editor"))) -> JSONResponse:
    services = get_services(request)
    set_id = access.deployment_set.id
    validation = None
    async with services.db.connection() as conn, conn.transaction():
        draft = await drafts_store.get(conn, set_id)
        sha = sha256_hex(draft.document) if draft.document is not None else None
        if sha is not None:
            validation = await validations_store.get(conn, set_id, bytes.fromhex(sha), services.gatewayd_version)
    body = {
        "set_id": str(set_id),
        "version": draft.version,
        "document": json.loads(draft.document) if draft.document is not None else None,
        "content_sha256": sha,
        "updated_by": draft.updated_by,
        "updated_at": utc_iso(draft.updated_at),
        "validation": validation_json(validation) if validation else None,
    }
    return JSONResponse(body, headers={"ETag": f'"{draft.version}"'})


@router.put("/deployment-sets/{set_id}/draft")
async def put_draft(request: Request, access: SetAccess = Depends(set_access("editor", "draft.update"))) -> JSONResponse:
    services = get_services(request)
    set_id = access.deployment_set.id
    entry = access.audit_entry(request, "draft.update")
    async with audited(services.db, entry):
        expected = parse_if_match(_if_match(request))
        entry.details["draft_version"] = expected
        body = await read_json(request, DraftBody)
        data = _canonical(body.document)
        sha = sha256_hex(data)
        entry.details["content_sha256"] = sha
        async with services.db.connection() as conn, conn.transaction():
            draft = await drafts_store.update(conn, set_id, expected, data, access.caller.subject)
            if draft is None:
                current = await drafts_store.get(conn, set_id)
                raise Problem(412, "version_conflict", "The draft changed.", headers={"ETag": f'"{current.version}"'})
            entry.details["draft_version"] = draft.version
            await write(conn, entry, "ok")
    body_out = {"version": draft.version, "content_sha256": sha, "updated_by": draft.updated_by, "updated_at": utc_iso(draft.updated_at)}
    return JSONResponse(body_out, headers={"ETag": f'"{draft.version}"'})
