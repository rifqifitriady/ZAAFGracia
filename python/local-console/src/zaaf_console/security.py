"""Local-server protections: Host/Origin allow-list (DNS rebinding), the CSRF header, response headers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response

from zaaf_console.problems import Problem, problem_response

CSRF_HEADER = "X-ZAAF-Console"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def allowed_hosts(port: int) -> frozenset[str]:
    return frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})


def allowed_origins(port: int) -> frozenset[str]:
    return frozenset({f"http://127.0.0.1:{port}", f"http://localhost:{port}"})


def install_local_security(app: FastAPI, port: int) -> None:
    hosts = allowed_hosts(port)
    origins = allowed_origins(port)

    @app.middleware("http")
    async def local_only(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        is_api = request.url.path == "/api" or request.url.path.startswith("/api/")
        refusal = _refusal(request, hosts, origins, is_api)
        if refusal is not None:
            return _with_security_headers(problem_response(refusal), no_store=True)
        return _with_security_headers(await call_next(request), no_store=is_api)


def _refusal(request: Request, hosts: frozenset[str], origins: frozenset[str], is_api: bool) -> Problem | None:
    if request.headers.get("host", "").lower() not in hosts:
        return Problem(403, "forbidden_host", "This console only answers on 127.0.0.1 or localhost.")
    origin = request.headers.get("origin")
    if origin is not None and origin.lower() not in origins:
        return Problem(403, "forbidden_origin", "Requests from other origins are not allowed.")
    if is_api and request.method not in SAFE_METHODS and request.headers.get(CSRF_HEADER) != "1":
        return Problem(403, "csrf_header_missing", f"Changes need the {CSRF_HEADER}: 1 header.")
    return None


def _with_security_headers(response: Response, *, no_store: bool) -> Response:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if no_store:
        response.headers["Cache-Control"] = "no-store"
    return response
