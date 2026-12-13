"""RFC 9457 Problem Details for every API error, with a stable `code` for the console."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

PROBLEM_MEDIA_TYPE = "application/problem+json"


class Problem(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        title: str,
        detail: str | None = None,
        *,
        headers: dict[str, str] | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(title)
        self.status = status
        self.code = code
        self.title = title
        self.detail = detail
        self.headers = headers or {}
        self.extra = extra


def problem_response(problem: Problem) -> JSONResponse:
    body: dict[str, Any] = {"type": "about:blank", "title": problem.title, "status": problem.status, "code": problem.code}
    if problem.detail is not None:
        body["detail"] = problem.detail
    body.update(problem.extra)
    return JSONResponse(body, status_code=problem.status, headers=problem.headers, media_type=PROBLEM_MEDIA_TYPE)


def _pointer(error: dict[str, Any]) -> str:
    """RFC 6901 JSON Pointer into the request body: ("body", "headers", 0, "a/b") -> "/headers/0/a~1b"."""
    if error.get("type") == "json_invalid":
        return ""  # the location is a character position in the text, not a field
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in error["loc"][1:])


def install_problem_handlers(app: FastAPI) -> None:
    @app.exception_handler(Problem)
    async def on_problem(_: Request, problem: Problem) -> JSONResponse:
        return problem_response(problem)

    @app.exception_handler(RequestValidationError)
    async def on_invalid_request(_: Request, error: RequestValidationError) -> JSONResponse:
        # Messages come from the field rules, never from the submitted values.
        errors = [{"pointer": _pointer(e), "message": e["msg"]} for e in error.errors()]
        return problem_response(Problem(400, "invalid_request", "The request body is not valid.", errors=errors))

    @app.exception_handler(StarletteHTTPException)
    async def on_http_error(_: Request, error: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code, "http_error")
        headers = dict(error.headers) if error.headers else None  # a 405 carries Allow
        return problem_response(Problem(error.status_code, code, str(error.detail), headers=headers))

    @app.exception_handler(Exception)
    async def on_unexpected(_: Request, __: Exception) -> JSONResponse:
        # Never echo the exception: it may hold paths, hashes or request data.
        return problem_response(Problem(500, "internal_error", "Something went wrong on the server."))
