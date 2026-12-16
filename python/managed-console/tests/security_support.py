"""A test app wired like the real one (problem handlers, `ConsoleSecurity`, static files) and a raw ASGI
driver for the requests an HTTP client library will not build: repeated headers, a header with CR/LF,
an absolute-form target, a body in many chunks without a Content-Length."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect

from zaaf_console_managed.problems import Problem, install_problem_handlers
from zaaf_console_managed.security import ConsoleSecurity
from zaaf_console_managed.settings import Settings, parse_settings
from zaaf_console_managed.static import mount_static

ORIGIN = "https://console.example.com"
HOST = "console.example.com"
CSRF = {"X-ZAAF-Console": "1", "Origin": ORIGIN}


def make_settings(origin: str = ORIGIN) -> Settings:
    return parse_settings({
        "public_origin": origin,
        "control_plane": {"url": "https://control.internal:8470"},
        "oidc": {"issuer": "https://idp.example.com", "client_id": "c"},
    })


def make_app(static_dir: Path, settings: Settings | None = None, *, handlers: bool = True) -> FastAPI:
    """`app.state.calls` records which handlers ran, so a refusal can be shown never to reach the app."""
    settings = settings or make_settings()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.calls = []
    if handlers:
        install_problem_handlers(app)
    app.add_middleware(ConsoleSecurity, settings=settings)

    @app.get("/api/ping")
    async def ping(request: Request) -> dict[str, Any]:
        app.state.calls.append("ping")
        return {"ok": True, "request_id": request.state.request_id}

    @app.post("/api/echo")
    async def echo(request: Request) -> dict[str, Any]:
        body = await request.body()
        app.state.calls.append("echo")
        return {"length": len(body)}

    @app.post("/api/stubborn")
    async def stubborn(request: Request) -> dict[str, str]:
        """A handler that carries on and answers 200 even when its body read was cut short."""
        try:
            async for _ in request.stream():
                pass
        except ClientDisconnect:
            pass
        app.state.calls.append("stubborn")
        return {"answered": "by the app"}

    @app.get("/api/boom")
    async def boom() -> None:
        raise RuntimeError("internal detail that must not leak")

    @app.get("/api/secret-boom")
    async def secret_boom() -> None:
        raise ValueError("TOKEN-IN-AN-EXCEPTION-MESSAGE")

    @app.get("/api/problem")
    async def problem() -> None:
        raise Problem(409, "demo", "A demo.")

    @app.get("/api/forge")
    async def forge() -> Response:
        """A handler that tries to weaken every header this layer owns."""
        return Response("{}", headers={
            "Content-Security-Policy": "default-src *",
            "X-Frame-Options": "SAMEORIGIN",
            "X-Content-Type-Options": "sniff",
            "Referrer-Policy": "unsafe-url",
            "Cache-Control": "public, max-age=999",
            "Strict-Transport-Security": "max-age=0",
            "X-Console-Request-ID": "forged-by-the-app",
        })

    @app.get("/api/stream")
    async def stream() -> StreamingResponse:
        async def chunks() -> AsyncIterator[bytes]:
            yield b"one"
            yield b"two"

        return StreamingResponse(chunks(), media_type="text/plain")

    @app.get("/api/late-boom")
    async def late_boom() -> StreamingResponse:
        async def chunks() -> AsyncIterator[bytes]:
            yield b"partial"
            raise RuntimeError("fails after the response has started")

        return StreamingResponse(chunks(), media_type="text/plain")

    @app.get("/auth/go")
    async def go() -> RedirectResponse:
        return RedirectResponse("/signin?error=state_invalid", status_code=302)

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "live"}

    mount_static(app, static_dir)
    return app


@dataclass
class Raw:
    messages: list[dict[str, Any]] = field(default_factory=list)

    @property
    def starts(self) -> list[dict[str, Any]]:
        return [m for m in self.messages if m["type"] == "http.response.start"]

    @property
    def status(self) -> int:
        assert len(self.starts) == 1, "exactly one response must start"
        return int(self.starts[0]["status"])

    @property
    def headers(self) -> list[tuple[str, str]]:
        return [(k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in self.starts[0]["headers"]]

    def values(self, name: str) -> list[str]:
        return [v for k, v in self.headers if k == name]

    def one(self, name: str) -> str:
        found = self.values(name)
        assert len(found) == 1, f"{name}: expected exactly one header, got {found}"
        return found[0]

    @property
    def body(self) -> bytes:
        return b"".join(m.get("body", b"") for m in self.messages if m["type"] == "http.response.body")

    def json(self) -> Any:
        return json.loads(self.body)


def hdrs(*pairs: tuple[str, str], host: str | None = HOST) -> list[tuple[bytes, bytes]]:
    """Request headers as ASGI wants them; `host=None` leaves `Host` out."""
    built = [(b"host", host.encode("latin-1"))] if host is not None else []
    return built + [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in pairs]


def run_asgi(
    app: Any,
    method: str = "GET",
    path: str = "/api/ping",
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    body: Iterable[bytes] = (),
    query: bytes = b"",
    raw_path: bytes | None = None,
) -> Raw:
    """Calls the app once with an HTTP scope; `body` is delivered as one message per item."""
    chunks = list(body) or [b""]
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": raw_path if raw_path is not None else path.encode("latin-1", "replace"),
        "query_string": query,
        "root_path": "",
        "headers": hdrs() if headers is None else headers,
        "client": ("203.0.113.9", 50000),
        "server": ("console.example.com", 443),
    }
    result = Raw()

    async def drive() -> None:
        finished = asyncio.Event()
        pending = list(chunks)

        async def receive() -> dict[str, Any]:
            if pending:
                piece = pending.pop(0)
                return {"type": "http.request", "body": piece, "more_body": bool(pending)}
            await finished.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            result.messages.append(message)

        try:
            await app(scope, receive, send)
        finally:
            finished.set()

    asyncio.run(drive())
    return result
