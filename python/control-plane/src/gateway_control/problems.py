"""RFC 9457 problem responses with a stable `code` and the request id (spec §8), and the JSON body
reader every mutating endpoint uses (content type, 4 MiB cap, `extra="forbid"` models, pointers)."""

from __future__ import annotations

import re
from typing import Any, TypeVar

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from gateway_distributor.errors import SourceError

PROBLEM_MEDIA_TYPE = "application/problem+json"
MAX_BODY_BYTES = 4_194_304
# Free text that reaches PostgreSQL or the audit log: no C0 control characters (a NUL cannot be
# stored in `text` or `jsonb`) and no DEL. Lone surrogates fail pydantic's string check as well.
CLEAN_TEXT_PATTERN = r"^[^\x00-\x1f\x7f]*$"
BIGINT_MAX = 2**63 - 1


def is_clean_text(value: str) -> bool:
    """True when `value` has no control character and no lone surrogate (see CLEAN_TEXT_PATTERN)."""
    return not any(ord(c) < 0x20 or ord(c) == 0x7F or 0xD800 <= ord(c) <= 0xDFFF for c in value)


def storable_text(value: str) -> str:
    """`value` with every character that cannot be stored replaced by U+FFFD."""
    return "".join("\ufffd" if not is_clean_text(c) else c for c in value)

M = TypeVar("M", bound=BaseModel)


class Problem(SourceError):
    """An error with a stable `code`. It is also what the database layer raises when the database is
    unavailable, so the distributor core ends a stream with `UNAVAILABLE <code>` (`SourceError`)."""

    def __init__(
        self,
        status: int,
        code: str,
        title: str,
        *,
        headers: dict[str, str] | None = None,
        errors: list[dict[str, str]] | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.title = title
        self.headers = headers or {}
        self.errors = errors
        self.extra = extra


def request_id_of(scope_state: dict[str, Any]) -> str:
    return str(scope_state.get("request_id", ""))


def problem_response(state: dict[str, Any], problem: Problem) -> JSONResponse:
    """`state` is the ASGI scope's "state" dict: the request id is read from it and the code stored
    in it for the request log."""
    state["problem_code"] = problem.code
    body: dict[str, Any] = {
        "type": "about:blank",
        "title": problem.title,
        "status": problem.status,
        "code": problem.code,
        "request_id": request_id_of(state),
    }
    if problem.errors is not None:
        body["errors"] = problem.errors
    body.update(problem.extra)
    return JSONResponse(body, status_code=problem.status, headers=problem.headers, media_type=PROBLEM_MEDIA_TYPE)


def pointer(location: tuple[Any, ...]) -> str:
    """RFC 6901 pointer for a pydantic error location: ("document",) -> "/document"."""
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in location)


def install_problem_handlers(app: FastAPI) -> None:
    @app.exception_handler(Problem)
    async def on_problem(request: Request, problem: Problem) -> JSONResponse:
        return problem_response(request.scope.setdefault("state", {}), problem)

    @app.exception_handler(RequestValidationError)
    async def on_invalid(request: Request, error: RequestValidationError) -> JSONResponse:
        # Query and path parameters: messages come from the field rules. A few parsers quote one
        # character of the caller's own input (uuid_parsing); nothing else of it is echoed.
        errors = [
            {"code": str(e["type"]), "pointer": "", "message": f"{e['loc'][-1]}: {e['msg']}"} for e in error.errors()
        ]
        problem = Problem(422, "request_invalid", "The request is not valid.", errors=errors)
        return problem_response(request.scope.setdefault("state", {}), problem)

    @app.exception_handler(StarletteHTTPException)
    async def on_http_error(request: Request, error: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code, "http_error")
        title = {404: "Not found.", 405: "Method not allowed."}.get(error.status_code, "HTTP error.")
        headers = dict(error.headers) if error.headers else None
        return problem_response(request.scope.setdefault("state", {}), Problem(error.status_code, code, title, headers=headers))


async def read_json(request: Request, model: type[M]) -> M:
    """Reads and validates a JSON body: 415 without application/json, 413 past 4 MiB (the stream is
    cut at the cap), 422 with pointers for invalid JSON, unknown or mistyped fields."""
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise Problem(415, "unsupported_media_type", "The request body must be application/json.")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise Problem(413, "payload_too_large", "The request body is larger than 4 MiB.")
    try:
        return model.model_validate_json(bytes(body))
    except ValidationError as error:
        errors = [{"code": str(e["type"]), "pointer": pointer(tuple(e["loc"])), "message": e["msg"]} for e in error.errors()]
        raise Problem(422, "request_invalid", "The request body is not valid.", errors=errors) from None


ETAG_RE = re.compile(r'"(0|[1-9][0-9]{0,17})"')


def if_match_of(request: Request) -> str | None:
    """The `If-Match` field value, None when absent. Repeated headers are one comma-separated list
    (RFC 9110 §5.3), which parse_if_match refuses; `request.headers.get` would see only the first."""
    values = request.headers.getlist("if-match")
    return ", ".join(values) if values else None


def parse_if_match(value: str | None) -> int:
    """`If-Match: "<decimal>"`, one strong ETag: 428 when missing; 400 when weak, `*`, a list or
    not a number."""
    if value is None:
        raise Problem(428, "precondition_required", 'This request needs an If-Match header such as "3".')
    match = ETAG_RE.fullmatch(value.strip())
    if match is None:
        raise Problem(400, "if_match_invalid", 'If-Match must be one strong ETag such as "3".')
    return int(match.group(1))
