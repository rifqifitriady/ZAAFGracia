"""RFC 9457 Problem Details in the control plane's shape: `code` and `request_id` on every error.

The console server never echoes IdP or control-plane text: every title is fixed here.
"""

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
        *,
        headers: dict[str, str] | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.title = title
        self.headers = headers or {}
        self.extra = extra


def problem_response(state: dict[str, Any], problem: Problem) -> JSONResponse:
    """`state` is the ASGI scope's "state" dict: the request id is read from it and the code stored
    in it for the request log."""
    state["problem_code"] = problem.code
    body: dict[str, Any] = {
        "type": "about:blank",
        "title": problem.title,
        "status": problem.status,
        "code": problem.code,
        "request_id": str(state.get("request_id", "")),
    }
    body.update(problem.extra)
    return JSONResponse(body, status_code=problem.status, headers=problem.headers, media_type=PROBLEM_MEDIA_TYPE)


def install_problem_handlers(app: FastAPI) -> None:
    @app.exception_handler(Problem)
    async def on_problem(request: Request, problem: Problem) -> JSONResponse:
        return problem_response(request.scope.setdefault("state", {}), problem)

    @app.exception_handler(RequestValidationError)
    async def on_invalid(request: Request, _: RequestValidationError) -> JSONResponse:
        problem = Problem(400, "request_invalid", "The request is not valid.")
        return problem_response(request.scope.setdefault("state", {}), problem)

    @app.exception_handler(StarletteHTTPException)
    async def on_http_error(request: Request, error: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code, "http_error")
        title = {404: "Not found.", 405: "Method not allowed."}.get(error.status_code, "HTTP error.")
        headers = dict(error.headers) if error.headers else None
        return problem_response(request.scope.setdefault("state", {}), Problem(error.status_code, code, title, headers=headers))
