"""Console API for U3: runtime status, Apply, Rollback, history, activity and Adopt live file.

Contract: `.superpowers/sdd/U3-api-contract.md`. For every POST the order is: apply mode, body, replay of a
stored outcome (§1, before If-Match, re-auth and the lock), the same operation still in flight (§2, 409),
then the operation is claimed (in flight from here, so a poll of `GET /apply/{id}` is 409, never 404), then
If-Match, the version check, re-auth (Apply and Rollback) and the applier. The claim is released when the
request ends; a refused request is not stored. Refusals before the write are problem+json
with `errors[]`; once the file is written the answer is 200 and `state` is the truth.

Blocking work (audit reads and appends, history, applied.json, argon2) runs in a worker thread.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from zaaf_console.api_auth import active_session, services
from zaaf_console.api_console import read_bounded
from zaaf_console.applier import ApplyRefused, Operation
from zaaf_console.apply_file import ApplyFileError, serialise
from zaaf_console.audit import MAX_TEXT, audit_problems
from zaaf_console.files import parse_json
from zaaf_console.problems import Problem
from zaaf_console.runtime import apply_capability
from zaaf_console.sessions import Session

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/console", dependencies=[Depends(active_session)])

MAX_BODY_BYTES = 4 * 1024
UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
HISTORY_ID = r"^[0-9]{13}-[0-9a-f]{12}$"
_UUID = re.compile(UUID)
_ETAG = re.compile(r'^"(0|[1-9][0-9]{0,17})"$')
# History load failures: an unknown revision is 404, a damaged one is a server-side problem.
_HISTORY_STATUS = {"history_not_found": 404}


class ApplyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(pattern=UUID)
    draft_version: int = Field(ge=1)
    password: str | None = Field(default=None, max_length=1024)
    acknowledge: Literal["restart_pending"] | None = None


class RollbackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(pattern=UUID)
    history_id: str = Field(pattern=HISTORY_ID)
    password: str | None = Field(default=None, max_length=1024)
    acknowledge: Literal["restart_pending"] | None = None


class AdoptBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(pattern=UUID)


def _apply_services(request: Request):  # -> Services with `apply` set
    svc = services(request)
    if svc.apply is None:
        raise Problem(409, "apply_not_configured", "Start zaaf-console with --admin-socket to enable Apply.")
    return svc


def _too_large() -> Problem:
    return Problem(413, "request_too_large", f"The request is larger than {MAX_BODY_BYTES} bytes.")


async def _body[M: BaseModel](request: Request, model: type[M]) -> M:
    raw = await read_bounded(request, MAX_BODY_BYTES, _too_large)
    try:
        return model.model_validate_json(raw)
    except ValidationError as error:
        # Same shape as FastAPI's own body errors, so the Problem handler answers 400 invalid_request.
        raise RequestValidationError([{**e, "loc": ("body", *e["loc"])} for e in error.errors()]) from None


def _if_match(request: Request) -> int:
    header = request.headers.get("if-match")
    if header is None:
        raise Problem(428, "precondition_required", "Send If-Match with the version you reviewed.")
    match = _ETAG.match(header.strip())
    if match is None:
        raise Problem(412, "version_conflict", "The version you reviewed is not current.")
    return int(match.group(1))


async def _replay_or_claim(svc: Any, operation_id: str, kind: str) -> dict[str, Any] | None:
    """§1: a stored outcome is answered as is (200), by the route that ran it (another kind of operation with
    that id is 409 `operation_conflict`, Task 4 review M4). §2: the same operation still in flight is 409.

    Otherwise the operation is claimed (in flight from here, before re-auth, `gatewayd check` and the reload),
    and the caller must release it in `finally`. A request refused later is released and not stored."""
    applier = svc.apply.applier
    await applier.reconcile()  # a dangling `started` record becomes an outcome before anyone looks it up
    stored = await run_in_threadpool(applier.stored_outcome, operation_id)
    if stored is not None:
        if stored.get("kind") != kind:
            raise Problem(409, "operation_conflict", "This operation id was used for another kind of operation.",
                          errors=[])
        return stored
    if not applier.claim(operation_id):
        raise Problem(409, "apply_in_progress", "This operation is still running.", errors=[])
    return None


async def _audit(svc: Any, record: dict[str, Any]) -> None:
    """Appends a record about a refusal. The refusal is answered even when the log cannot be written."""
    try:
        await run_in_threadpool(svc.apply.audit.append, record)
    except (OSError, ValueError):
        _log.exception("The audit log could not be written.")


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


async def _reauthenticate(svc: Any, session: Session, password: str | None, started: float) -> None:
    """Apply and Rollback need the password again after 10 minutes. Failure is 403 (or 429), never 401."""
    if not svc.sessions.reauth_due(session):
        return
    if password is None:
        raise Problem(403, "reauth_required", "Enter your password to continue.", errors=[])
    key = f"apply:{session.username}"
    retry_after = svc.throttle.begin_attempt(key)
    if retry_after is not None:
        raise Problem(
            429, "login_locked", "Too many failed attempts.", f"Try again in {retry_after} seconds.",
            headers={"Retry-After": str(retry_after)}, retry_after=retry_after, errors=[],
        )
    if await run_in_threadpool(svc.auth.verify, session.username, password) is None:
        await _audit(svc, {"kind": "reauth_failed", "phase": "single", "user": session.username,
                           "http_status": 403, "duration_ms": _elapsed_ms(started)})
        raise Problem(403, "reauth_failed", "The password is incorrect.", errors=[])
    svc.throttle.record_success(key)
    svc.sessions.mark_reauth(session.id)


async def _refused(svc: Any, session: Session, operation_id: str, refused: ApplyRefused, started: float) -> Problem:
    """A precondition failed after authentication: audited as `apply_refused` (code and pointers only)."""
    await _audit(svc, {
        "kind": "apply_refused", "phase": "single", "operation_id": operation_id, "user": session.username,
        "code": refused.code[:MAX_TEXT], **audit_problems(refused.problems),
        "http_status": refused.status, "duration_ms": _elapsed_ms(started),
    })
    return Problem(refused.status, refused.code, str(refused), errors=refused.problems)


async def _run(svc: Any, session: Session, op: Operation, started: float) -> dict[str, Any]:
    applier = svc.apply.applier
    replayed = applier.result(op.operation_id) is not None  # finished meanwhile: answer it, change nothing
    try:
        result = await applier.run(op)
    except ApplyRefused as refused:
        raise await _refused(svc, session, op.operation_id, refused, started) from None
    except ApplyFileError as error:
        raise Problem(500, error.code, str(error), errors=[]) from None
    finally:
        svc.apply.runtime.invalidate()
    if not replayed and result["state"] in ("active", "restart_pending"):
        svc.base.set(parse_json(op.data))  # what the live file now holds is the new diff base
    return result


@router.get("/runtime")
async def runtime(request: Request) -> dict[str, Any]:
    svc = services(request)
    if svc.apply is None:
        return {"apply": apply_capability(None), "runtime": None}
    snapshot = await svc.apply.runtime.snapshot()
    return {"apply": apply_capability(snapshot), "runtime": snapshot}


@router.post("/apply")
async def apply(request: Request, session: Annotated[Session, Depends(active_session)]) -> dict[str, Any]:
    started = time.monotonic()
    svc = _apply_services(request)
    body = await _body(request, ApplyBody)
    if (stored := await _replay_or_claim(svc, body.operation_id, "apply")) is not None:
        return stored
    try:
        return await _apply_claimed(request, svc, session, body, started)
    finally:
        svc.apply.applier.release(body.operation_id)


async def _apply_claimed(request: Request, svc: Any, session: Session, body: ApplyBody, started: float) -> dict[str, Any]:
    if_match = _if_match(request)
    draft = svc.drafts.get()
    if if_match != draft.version or body.draft_version != draft.version:
        raise Problem(412, "version_conflict", "The draft changed since you reviewed it.",
                      current_version=draft.version, errors=[])
    await _reauthenticate(svc, session, body.password, started)
    try:
        data = serialise(draft.document)
    except ApplyFileError as error:
        raise Problem(413, error.code, str(error), errors=[]) from None
    op = Operation(body.operation_id, "apply", session.username, data, draft_version=draft.version,
                   acknowledge_restart=body.acknowledge == "restart_pending")
    return await _run(svc, session, op, started)


@router.get("/apply/{operation_id}")
async def apply_result(request: Request, operation_id: str) -> dict[str, Any]:
    svc = _apply_services(request)
    unknown = Problem(404, "operation_unknown", "No such operation.", errors=[])
    if not _UUID.match(operation_id):
        raise unknown
    applier = svc.apply.applier
    if (stored := applier.result(operation_id)) is not None:
        return stored
    if not applier.busy():
        await applier.reconcile()  # settles a deferred interrupted operation once the evidence is there (M3)
    if applier.in_flight(operation_id):
        raise Problem(409, "apply_in_progress", "This operation is still running.", errors=[])
    stored = await run_in_threadpool(applier.stored_outcome, operation_id)
    if stored is None:
        raise unknown
    return stored


@router.post("/rollback")
async def rollback(request: Request, session: Annotated[Session, Depends(active_session)]) -> dict[str, Any]:
    started = time.monotonic()
    svc = _apply_services(request)
    body = await _body(request, RollbackBody)
    if (stored := await _replay_or_claim(svc, body.operation_id, "rollback")) is not None:
        return stored
    try:
        return await _rollback_claimed(request, svc, session, body, started)
    finally:
        svc.apply.applier.release(body.operation_id)


async def _rollback_claimed(
    request: Request, svc: Any, session: Session, body: RollbackBody, started: float
) -> dict[str, Any]:
    if_match = _if_match(request)
    seq = await _applied_seq(svc)
    if if_match != seq:
        raise Problem(412, "version_conflict", "Another apply or rollback happened since you looked.",
                      applied_seq=seq, errors=[])
    await _reauthenticate(svc, session, body.password, started)
    try:
        data = await run_in_threadpool(svc.apply.history.load, body.history_id)
    except ApplyFileError as error:
        raise Problem(_HISTORY_STATUS.get(error.code, 500), error.code, str(error), errors=[]) from None
    op = Operation(body.operation_id, "rollback", session.username, data, history_id=body.history_id,
                   acknowledge_restart=body.acknowledge == "restart_pending", expected_seq=if_match)
    return await _run(svc, session, op, started)


async def _applied_seq(svc: Any) -> int:
    try:
        applied = await run_in_threadpool(svc.apply.applier.applied_state)
    except ApplyFileError as error:
        raise Problem(500, error.code, str(error), errors=[]) from None
    return applied.seq if applied is not None else 0


@router.get("/history")
def history(request: Request) -> dict[str, Any]:
    svc = _apply_services(request)
    try:
        applied = svc.apply.applier.applied_state()  # includes a state the applier could not save yet
    except ApplyFileError as error:
        raise Problem(500, error.code, str(error)) from None
    entries = [
        {"history_id": e.history_id, "sha256": e.sha256, "saved_at_ms": e.saved_at_ms,
         "current": applied is not None and e.sha256 == applied.sha256}
        for e in svc.apply.history.list()
    ]
    return {"applied_seq": applied.seq if applied else 0, "entries": entries}


@router.get("/activity")
def activity(
    request: Request,
    kind: Annotated[str | None, Query(max_length=64)] = None,
    state: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[int | None, Query(ge=1)] = None,
) -> dict[str, Any]:
    svc = _apply_services(request)
    try:
        records = svc.apply.audit.query(kind=kind, state=state, limit=limit, before=before)
    except (ValueError, KeyError, OSError):
        _log.exception("The audit log could not be read.")
        raise Problem(500, "audit_unreadable", "The audit log could not be read.") from None
    return {"records": records}


@router.post("/adopt-live")
async def adopt_live(request: Request, session: Annotated[Session, Depends(active_session)]) -> dict[str, Any]:
    started = time.monotonic()
    svc = _apply_services(request)
    body = await _body(request, AdoptBody)
    if (stored := await _replay_or_claim(svc, body.operation_id, "adopt")) is not None:
        return stored
    try:
        return await _adopt_claimed(request, svc, session, body, started)
    finally:
        svc.apply.applier.release(body.operation_id)


async def _adopt_claimed(request: Request, svc: Any, session: Session, body: AdoptBody, started: float) -> dict[str, Any]:
    if_match = _if_match(request)
    applier = svc.apply.applier
    replayed = applier.result(body.operation_id) is not None
    try:
        result, data = await applier.adopt_live(operation_id=body.operation_id, user=session.username,
                                                expected_seq=if_match)
    except ApplyRefused as refused:
        raise await _refused(svc, session, body.operation_id, refused, started) from None
    except ApplyFileError as error:
        raise Problem(500, error.code, str(error), errors=[]) from None
    finally:
        svc.apply.runtime.invalidate()
    if not replayed:
        svc.base.set(parse_json(data))  # the live file is the diff base now; the draft is kept
    return result
