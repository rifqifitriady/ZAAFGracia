"""Console API: context, draft (ETag / If-Match), validate, explain and diff.

The diff base is `services.base`: the --config file, or in apply mode the applied revision (Apply, Rollback
and Adopt move it). Apply mode also adds `restart_required` to the diff and the Apply capability to /context.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from zaaf_console.api_auth import active_session, services
from zaaf_console.diff import diff
from zaaf_console.drafts import MAX_DOCUMENT_BYTES, VersionConflict
from zaaf_console.files import parse_json
from zaaf_console.gatewayd import ExplainInput, GatewaydError, GatewaydResult
from zaaf_console.problems import Problem
from zaaf_console.restart_check import restart_required
from zaaf_console.runtime import apply_capability
from zaaf_console.sessions import Session

router = APIRouter(prefix="/api/console", dependencies=[Depends(active_session)])

# No leading zeros: "01" is not the version 1 the server issued.
_ETAG = re.compile(r'^"(0|[1-9][0-9]{0,17})"$')
MAX_EXPLAIN_BYTES = 64 * 1024
# A configuration is a few levels deep. A cap keeps json, json.dumps and diff far from Python's recursion limit.
MAX_DRAFT_DEPTH = 64
HTTP_TOKEN = r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}$"


class HeaderField(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=HTTP_TOKEN)
    value: str = Field(max_length=1024, pattern=r"^[\x20-\x7e]*$")


class ExplainBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host: str = Field(pattern=r"^[A-Za-z0-9.:\[\]-]{1,261}$")
    method: str = Field(pattern=r"^[A-Z]{1,16}$")
    path: str = Field(pattern=r"^/[\x21-\x7e]{0,2047}$")
    headers: list[HeaderField] = Field(default_factory=list, max_length=32)
    listener: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,62}$")


def _nesting_depth(document: Any) -> int:
    """Depth of nested objects and arrays (a flat object is 1), counted without recursion."""
    deepest = 0
    pending = [(document, 1)]
    while pending:
        value, depth = pending.pop()
        if isinstance(value, dict):
            children = list(value.values())
        elif isinstance(value, list):
            children = value
        else:
            continue
        deepest = max(deepest, depth)
        pending.extend((child, depth + 1) for child in children)
    return deepest


def etag(version: int) -> str:
    return f'"{version}"'


async def read_bounded(request: Request, limit: int, too_large: Callable[[], Problem]) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise too_large()
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise too_large()
        chunks.append(chunk)
    return b"".join(chunks)


def _draft_too_large() -> Problem:
    return Problem(413, "draft_too_large", f"The draft is larger than {MAX_DOCUMENT_BYTES} bytes.")


def _explain_too_large() -> Problem:
    return Problem(413, "request_too_large", f"The request is larger than {MAX_EXPLAIN_BYTES} bytes.")


def _gatewayd_problem(error: GatewaydError) -> Problem:
    if error.kind == "timeout":
        return Problem(504, "gatewayd_timeout", "The validator did not answer in time.", str(error))
    code = "gatewayd_output_too_large" if error.kind == "output_too_large" else "gatewayd_failed"
    return Problem(502, code, "The validator could not be run.", str(error))


def _validation(version: int, result: GatewaydResult) -> dict[str, Any]:
    if result.exit_code == 0:
        return {"version": version, "valid": True, "errors": []}
    if result.exit_code == 1:
        return {"version": version, "valid": False, "errors": result.payload.get("errors", [])}
    raise Problem(502, "gatewayd_failed", "The validator could not be run.", "unexpected exit status 2")


@router.get("/context")
async def context(request: Request, session: Annotated[Session, Depends(active_session)]) -> dict[str, Any]:
    svc = services(request)
    snapshot = await svc.apply.runtime.snapshot() if svc.apply is not None else None
    return {
        "mode": "local",
        "source": "file",
        "runtime_connected": bool(snapshot and snapshot["reachable"] and snapshot["ready"]),
        "capabilities": {"validate": True, "explain": True, "apply": apply_capability(snapshot)},
        "user": session.username,
    }


@router.get("/draft")
async def get_draft(request: Request, response: Response) -> dict[str, Any]:
    svc = services(request)
    draft = svc.drafts.get()
    response.headers["ETag"] = etag(draft.version)
    return {"version": draft.version, "draft": draft.document, "base": svc.base.get()}


@router.put("/draft")
async def put_draft(request: Request, response: Response) -> dict[str, Any]:
    if_match = request.headers.get("if-match")
    if if_match is None:
        raise Problem(428, "precondition_required", "Send If-Match with the draft version you edited.")
    body = await read_bounded(request, MAX_DOCUMENT_BYTES, _draft_too_large)
    try:
        document = parse_json(body)  # refuses NaN and Infinity; ValueError covers bad UTF-8 and bad JSON
    except (ValueError, RecursionError):
        raise Problem(400, "invalid_draft", "The draft is not valid JSON.") from None
    if not isinstance(document, dict):
        raise Problem(400, "invalid_draft", "The draft must be a JSON object.")
    if _nesting_depth(document) > MAX_DRAFT_DEPTH:
        raise Problem(400, "invalid_draft", f"The draft is nested more than {MAX_DRAFT_DEPTH} levels deep.")
    drafts = services(request).drafts
    match = _ETAG.match(if_match.strip())
    try:
        if match is None:
            raise VersionConflict(drafts.get().version)
        draft = drafts.put(document, int(match.group(1)))
    except VersionConflict as conflict:
        raise Problem(
            412,
            "version_conflict",
            "The draft was changed somewhere else.",
            current_version=conflict.current_version,
        ) from None
    except UnicodeEncodeError:  # a lone surrogate (\\ud800) parses but cannot be stored as UTF-8
        raise Problem(400, "invalid_draft", "The draft contains text that cannot be stored.") from None
    except OSError:  # the message holds paths, so it is not shown; the old draft is still in place
        raise Problem(500, "draft_write_failed", "The draft could not be saved.") from None
    response.headers["ETag"] = etag(draft.version)
    return {"version": draft.version}


@router.post("/validate")
async def validate(request: Request) -> dict[str, Any]:
    svc = services(request)
    draft = svc.drafts.get()
    try:
        result = await svc.gatewayd.check(draft.document)
    except GatewaydError as error:
        raise _gatewayd_problem(error) from None
    return _validation(draft.version, result)


@router.post("/explain")
async def explain(request: Request) -> dict[str, Any]:
    # The body is read here, not declared as a parameter: FastAPI would parse it before the session gate runs.
    raw = await read_bounded(request, MAX_EXPLAIN_BYTES, _explain_too_large)
    try:
        body = ExplainBody.model_validate_json(raw)
    except ValidationError as error:
        # Same shape as FastAPI's own body errors, so the Problem handler answers 400 invalid_request.
        raise RequestValidationError([{**e, "loc": ("body", *e["loc"])} for e in error.errors()]) from None
    svc = services(request)
    draft = svc.drafts.get()
    explain_input = ExplainInput(
        host=body.host,
        method=body.method,
        path=body.path,
        headers=[(h.name, h.value) for h in body.headers],
        listener=body.listener,
    )
    try:
        result = await svc.gatewayd.explain(draft.document, explain_input)
    except GatewaydError as error:
        raise _gatewayd_problem(error) from None
    if result.exit_code == 2:
        raise Problem(
            400,
            "invalid_explain_request",
            "gatewayd rejected the request description.",
            errors=result.payload.get("errors", []),
        )
    if result.exit_code == 1:
        return _validation(draft.version, result)
    return {**result.payload, "version": draft.version, "valid": True}


@router.get("/diff")
async def get_diff(request: Request) -> dict[str, Any]:
    svc = services(request)
    draft = svc.drafts.get()
    base = svc.base.get()
    try:
        changes = diff(base, draft.document)
    except RecursionError:
        raise Problem(500, "diff_failed", "The changes could not be compared.") from None
    body: dict[str, Any] = {"version": draft.version, "changes": changes}
    if svc.apply is not None:
        body["restart_required"] = restart_required(base, draft.document)
    return body
