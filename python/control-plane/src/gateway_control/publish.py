"""Drafts and publish (spec §7).

`PUT .../draft` is a compare-and-set on the draft version. `POST .../publish` runs in one
transaction: lock the set row, check the generation (`If-Match`), the draft version, that the exact
content passed `gatewayd check` with the running gatewayd version, that it differs from the current
revision, then insert the revision, its rollout (C3 §4.2), its audit row and its outbox row (with
NOTIFY) and commit. `rollout.mode = "immediate"` skips the canary and needs admin (C3 §7.2).

`POST .../rollback` (C3 §5) republishes an older revision's content as a new generation: re-validated
with the running gatewayd, then committed as publish is, with an `immediate` rollout to every node.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from gateway_control.audit import AuditEntry, audited, write
from gateway_control.logs import log
from gateway_control.problems import BIGINT_MAX, Problem, if_match_of, parse_if_match, read_json
from gateway_control.rbac import SetAccess, forbidden, meets, set_access
from gateway_control.services import Services, get_services
from gateway_control.store import drafts as drafts_store
from gateway_control.store import outbox as outbox_store
from gateway_control.store import revisions as revisions_store
from gateway_control.store import rollouts as rollouts_store
from gateway_control.store import set_policies as policies_store
from gateway_control.store import sets as sets_store
from gateway_control.store import validations as validations_store
from gateway_control.store.drafts import MAX_DOCUMENT_BYTES, canonical_bytes, sha256_hex
from gateway_control.store.pool import Connection, utc_iso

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
        # The JSON parser already refused invalid Unicode and over-long integers; what json.dumps
        # still refuses is a non-finite number (NaN, infinity, an exponent past float range) or an
        # integer too long to write.
        raise Problem(422, "request_invalid", "The request body is not valid.",
                      errors=[{"code": "number_invalid", "pointer": "/document", "message": "the document must not contain NaN, infinity or a number too large to write"}]) from None
    if len(data) > MAX_DOCUMENT_BYTES:
        raise Problem(413, "document_too_large", "The document is larger than 4 MiB.")
    return data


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
        expected = parse_if_match(if_match_of(request))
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


class RolloutOption(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["canary", "immediate"] = "canary"


class PublishBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Strict: the version the publisher reviewed is a JSON integer, not "1", 1.0 or true.
    draft_version: int = Field(ge=0, strict=True)
    rollout: RolloutOption | None = None


def unchanged(latest: revisions_store.Revision | None, sha: bytes, policy: policies_store.SetPolicy) -> bool:
    """True when a new revision would repeat the newest one: the same content AND the same staleness
    limit. The limit is stored with the revision outside `content_sha256`, so a policy change alone
    is a change a publish or rollback may apply (C3 §7.2)."""
    return latest is not None and latest.content_sha256 == sha and latest.max_stale_seconds == policy.max_stale_seconds


async def before_commit(conn: Connection, set_id: UUID, generation: int) -> None:
    """Runs after the publish inserts, before COMMIT. A no-op; tests replace it to inject a crash."""


@router.post("/deployment-sets/{set_id}/publish")
async def publish(request: Request, access: SetAccess = Depends(set_access("publisher", "revision.publish"))) -> JSONResponse:
    services = get_services(request)
    set_id = access.deployment_set.id
    entry = access.audit_entry(request, "revision.publish")
    async with audited(services.db, entry):
        expected_generation = parse_if_match(if_match_of(request))
        body = await read_json(request, PublishBody)
        requested_mode = body.rollout.mode if body.rollout is not None else "canary"
        entry.details["draft_version"] = body.draft_version
        if body.rollout is not None:
            entry.details["rollout_mode"] = requested_mode
        if requested_mode == "immediate" and not meets(access.role, "admin"):
            raise forbidden("admin")  # skipping every canary is an admin's call (C3 §2.3 item 2)
        async with services.db.connection() as conn, conn.transaction():
            # Explicit, so a server default of REPEATABLE READ or SERIALIZABLE cannot make the reads
            # below use a snapshot from before the set lock was granted.
            await conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await conn.execute("SET LOCAL statement_timeout = '10s'")
            try:
                await sets_store.lock(conn, set_id)
            except psycopg.errors.LockNotAvailable:
                raise Problem(503, "set_busy", "Another publish holds this deployment set.", headers={"Retry-After": "1"}) from None
            generation = await revisions_store.current_generation(conn, set_id)
            etag = {"ETag": f'"{generation}"'}
            if generation != expected_generation:
                raise Problem(412, "generation_conflict", "The deployment set was published meanwhile.", headers=etag)
            draft = await drafts_store.get(conn, set_id)
            if draft.version != body.draft_version:
                raise Problem(412, "version_conflict", "The draft changed after you reviewed it.", headers=etag)
            if draft.document is None:
                raise Problem(409, "draft_empty", "The draft has no document yet.")
            sha = sha256_hex(draft.document)
            entry.details["content_sha256"] = sha
            validation = await validations_store.get(conn, set_id, bytes.fromhex(sha), services.gatewayd_version)
            if validation is None or not validation.valid:
                raise Problem(409, "not_validated", "This exact draft has not passed validation with the running gatewayd.")
            policy = await policies_store.get(conn, set_id)
            latest = await revisions_store.latest(conn, set_id)
            if unchanged(latest, bytes.fromhex(sha), policy):
                raise Problem(409, "no_changes", "The draft equals the current revision.")
            revision = await revisions_store.insert(
                conn, set_id, generation + 1, bytes.fromhex(sha), draft.document, access.caller.subject, draft.version,
                max_stale_seconds=policy.max_stale_seconds,
            )
            rollout, superseded = await rollouts_store.create(
                conn, set_id, revision.generation, requested_mode=requested_mode, actor=access.caller.subject,
                soak_seconds=policy.canary_soak_seconds,
            )
            # The generation and the rollout go only on the row committed with them; if the commit
            # fails, the `error` row written by `audited` does not name what does not exist.
            committed = {**entry.details, **rollout_details(revision.generation, rollout, superseded)}
            await write(conn, replace(entry, details=committed), "ok")
            await outbox_store.insert(conn, set_id, revision.generation)
            await before_commit(conn, set_id, revision.generation)
    log_rollout_created(rollout)
    location = f"/api/v1/deployment-sets/{set_id}/revisions/{revision.generation}"
    summary = {**rollout_summary(rollout), "cohort_size": len(rollout.cohort), "soak_seconds": rollout.soak_seconds}
    return JSONResponse(
        {**revision_json(revision), "rollout": summary},
        status_code=201,
        headers={"Location": location, "ETag": f'"{revision.generation}"'},
    )


class RollbackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: int = Field(ge=1, le=BIGINT_MAX, strict=True)
    reset_draft: StrictBool = False
    draft_version: int | None = Field(default=None, ge=0, le=BIGINT_MAX, strict=True)


async def _validation_for(
    services: Services, entry: AuditEntry, set_id: UUID, revision: revisions_store.Revision
) -> validations_store.Validation:
    """The validation of `revision`'s content with the running gatewayd: the stored row, or a new
    check whose result is stored (C3 §5 step 2). An invalid result is audited `invalid` and refused."""
    # validate.py imports this module (validation_json), so its names are imported here, not at the top.
    from gateway_control.validate import RUNNER_PROBLEMS, GatewaydError, ValidatorBusy, result_errors

    sha = revision.content_sha256
    async with services.db.connection() as conn, conn.transaction():
        validation = await validations_store.get(conn, set_id, sha, services.gatewayd_version)
    if validation is None:
        assert revision.document is not None
        try:
            result = await services.validator.check(revision.document)
            errors = result_errors(result)
        except ValidatorBusy:
            raise Problem(503, "validator_busy", "Too many validations are running.", headers={"Retry-After": "2"}) from None
        except GatewaydError as error:
            log("gatewayd_failed", level="warn", request_id=entry.request_id, reason=error.kind, exit_status=error.exit_status)
            status, code, title = RUNNER_PROBLEMS[error.kind]
            raise Problem(status, code, title) from None
        async with services.db.connection() as conn, conn.transaction():
            validation = await validations_store.upsert(conn, set_id, sha, services.gatewayd_version, result.exit_code == 0, errors)
    if not validation.valid:
        verdict = {"valid": False, "error_count": len(validation.errors), "error_codes": [e["code"] for e in validation.errors]}
        async with services.db.connection() as conn, conn.transaction():
            await write(conn, replace(entry, details={**entry.details, **verdict}), "invalid")
        raise Problem(422, "revision_invalid", "The revision's content does not pass validation with the running gatewayd.",
                      errors=validation.errors)
    return validation


@router.post("/deployment-sets/{set_id}/rollback")
async def rollback(request: Request, access: SetAccess = Depends(set_access("admin", "revision.rollback"))) -> JSONResponse:
    services = get_services(request)
    set_id = access.deployment_set.id
    entry = access.audit_entry(request, "revision.rollback")
    async with audited(services.db, entry):
        expected_generation = parse_if_match(if_match_of(request))
        body = await read_json(request, RollbackBody)
        if body.reset_draft != (body.draft_version is not None):
            message = "required when reset_draft is true" if body.reset_draft else "allowed only when reset_draft is true"
            raise Problem(422, "request_invalid", "The request body is not valid.",
                          errors=[{"code": "draft_version_rule", "pointer": "/draft_version", "message": message}])
        entry.details.update(rollback_of=body.generation, reset_draft=body.reset_draft, draft_version=body.draft_version)
        async with services.db.connection() as conn, conn.transaction():
            source = await revisions_store.get(conn, set_id, body.generation)
        if source is None:
            raise Problem(404, "revision_not_found", "Revision not found.")
        sha = source.content_sha256
        entry.details["content_sha256"] = sha.hex()
        await _validation_for(services, entry, set_id, source)
        assert source.document is not None
        async with services.db.connection() as conn, conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await conn.execute("SET LOCAL statement_timeout = '10s'")
            try:
                await sets_store.lock(conn, set_id)
            except psycopg.errors.LockNotAvailable:
                raise Problem(503, "set_busy", "Another publish holds this deployment set.", headers={"Retry-After": "1"}) from None
            generation = await revisions_store.current_generation(conn, set_id)
            etag = {"ETag": f'"{generation}"'}
            if generation != expected_generation:
                raise Problem(412, "generation_conflict", "The deployment set was published meanwhile.", headers=etag)
            validation = await validations_store.get(conn, set_id, sha, services.gatewayd_version)
            if validation is None or not validation.valid:
                raise Problem(409, "not_validated", "The revision's content is no longer validated with the running gatewayd.")
            policy = await policies_store.get(conn, set_id)
            latest = await revisions_store.latest(conn, set_id)
            if unchanged(latest, sha, policy):
                raise Problem(409, "no_changes", "The revision's content equals the current revision.")
            if body.draft_version is not None:
                draft = await drafts_store.update(conn, set_id, body.draft_version, source.document, access.caller.subject)
                if draft is None:
                    current = await drafts_store.get(conn, set_id)
                    raise Problem(412, "version_conflict", "The draft changed.", headers={"ETag": f'"{current.version}"'})
            else:
                draft = await drafts_store.get(conn, set_id)
            revision = await revisions_store.insert(
                conn, set_id, generation + 1, sha, source.document, access.caller.subject, source.draft_version,
                max_stale_seconds=policy.max_stale_seconds, rollback_of=source.generation,
            )
            rollout, superseded = await rollouts_store.create(
                conn, set_id, revision.generation, requested_mode="immediate", actor=access.caller.subject,
                soak_seconds=policy.canary_soak_seconds,
            )
            committed = {
                **entry.details,
                "generation": revision.generation,
                "rollout_id": str(rollout.id),
                "superseded_rollout_id": str(superseded) if superseded is not None else None,
            }
            await write(conn, replace(entry, details=committed), "ok")
            await outbox_store.insert(conn, set_id, revision.generation)
    log_rollout_created(rollout)
    draft_differs = draft.document is None or sha256_hex(draft.document) != sha.hex()
    location = f"/api/v1/deployment-sets/{set_id}/revisions/{revision.generation}"
    return JSONResponse(
        {**revision_json(revision), "rollout": rollout_summary(rollout), "draft_differs": draft_differs},
        status_code=201,
        headers={"Location": location, "ETag": f'"{revision.generation}"'},
    )


def rollout_details(generation: int, rollout: rollouts_store.Rollout, superseded: UUID | None) -> dict[str, Any]:
    """Audit details of a publish or rollback committed with its rollout (C3 §7.4)."""
    return {
        "generation": generation,
        "rollout_id": str(rollout.id),
        "rollout_mode": rollout.mode,
        "superseded_rollout_id": str(superseded) if superseded is not None else None,
    }


def rollout_summary(rollout: rollouts_store.Rollout) -> dict[str, Any]:
    return {"id": str(rollout.id), "mode": rollout.mode, "state": rollout.state}


def log_rollout_created(rollout: rollouts_store.Rollout) -> None:
    log(
        "rollout_created",
        set_id=rollout.set_id,
        rollout_id=rollout.id,
        mode=rollout.mode,
        state=rollout.state,
        target_generation=rollout.target_generation,
        cohort_size=len(rollout.cohort),
    )


def revision_json(revision: revisions_store.Revision) -> dict[str, Any]:
    body: dict[str, Any] = {
        "set_id": str(revision.set_id),
        "generation": revision.generation,
        "content_sha256": revision.content_sha256.hex(),
        "draft_version": revision.draft_version,
        "published_by": revision.published_by,
        "published_at": utc_iso(revision.published_at),
        "kind": revision.kind,
        "rollback_of": revision.rollback_of,
        "max_stale_seconds": revision.max_stale_seconds,
    }
    if revision.document is not None:
        body["document"] = json.loads(revision.document)
    return body
