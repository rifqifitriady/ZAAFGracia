"""A scripted stand-in for gatewayd's admin Unix socket, for tests.

Modelled on the real V6 admin server (apps/gatewayd/src/admin.rs): reason phrases, `cache-control: no-store`,
the problem+json body shape, 404/405 routing, a refused request body (400 `body_not_allowed`) and the
connection limit (503 `busy`, written without reading the request).
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# The real server's MAX_CONNECTIONS.
MAX_CONNECTIONS = 8

_REASONS = {
    200: "OK",
    400: "Bad Request",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    422: "Unprocessable Content",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}
_REQUEST_IDS = itertools.count(1)


@dataclass
class Reply:
    status: int = 200
    body: dict[str, Any] | bytes = field(default_factory=dict)
    delay: float = 0.0
    close_without_answer: bool = False
    content_type: str | None = None  # default: problem+json from 400 up, json below
    allow: str | None = None
    raw: bytes | None = None  # sent verbatim instead of an encoded answer (malformed-answer tests)

    def encode(self) -> bytes:
        if self.raw is not None:
            return self.raw
        payload = self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()
        kind = self.content_type or ("application/problem+json" if self.status >= 400 else "application/json")
        head = (
            f"HTTP/1.1 {self.status} {_REASONS.get(self.status, 'Status')}\r\n"
            f"content-type: {kind}\r\ncontent-length: {len(payload)}\r\ncache-control: no-store\r\nconnection: close\r\n"
        )
        if self.allow:
            head += f"allow: {self.allow}\r\n"
        return (head + "\r\n").encode() + payload


def problem(status: int, code: str, title: str = "problem", errors: list[dict[str, str]] | None = None) -> Reply:
    """The real server's problem+json body: type, title, status, code, request_id, errors (always present)."""
    body = {
        "type": "about:blank",
        "title": title,
        "status": status,
        "code": code,
        "request_id": f"admin-{next(_REQUEST_IDS)}",
        "errors": errors or [],
    }
    return Reply(status, body)


def short_socket_dir() -> Path:
    """sun_path is ~104 bytes on macOS; pytest's tmp_path is often longer. A private dir under /tmp."""
    return Path(tempfile.mkdtemp(prefix="zc-", dir="/tmp"))


class FakeAdmin:
    """Answers each request with `routes[(method, path)]`: a Reply or a callable returning one."""

    def __init__(self, socket_path: Path, *, max_connections: int = MAX_CONNECTIONS) -> None:
        self.path = socket_path
        self.max_connections = max_connections
        self.routes: dict[tuple[str, str], Reply | Callable[[], Reply]] = {}
        self.requests: list[tuple[str, str, bytes]] = []
        self._active = 0
        self._server: asyncio.AbstractServer | None = None

    async def __aenter__(self) -> FakeAdmin:
        self._server = await asyncio.start_unix_server(self._handle, path=str(self.path))
        return self

    async def __aexit__(self, *_: object) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if self._active >= self.max_connections:
                # The real server answers at once, without reading the request.
                await self._finish(reader, writer, problem(503, "busy", "too many admin connections"))
                return
            self._active += 1
            try:
                await self._serve(reader, writer)
            finally:
                self._active -= 1
        except (ConnectionError, asyncio.IncompleteReadError):
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        method, target, _ = head.split(b"\r\n", 1)[0].decode().split(" ", 2)
        self.requests.append((method, target, head))
        reply = self._route(method, target, head)
        if reply.delay:
            await asyncio.sleep(reply.delay)
        if reply.close_without_answer:
            writer.close()
            return
        await self._finish(reader, writer, reply)

    def _route(self, method: str, target: str, head: bytes) -> Reply:
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            name = name.strip().lower()
            if name == b"transfer-encoding" or (name == b"content-length" and value.strip() != b"0"):
                return problem(400, "body_not_allowed", "the request is not acceptable")
        route = self.routes.get((method, target))
        if route is None:
            allowed = sorted(m for (m, p) in self.routes if p == target)
            if allowed:
                reply = problem(405, "method_not_allowed", "method not allowed here")
                reply.allow = allowed[0]
                return reply
            return problem(404, "not_found", "no such admin endpoint")
        return route() if callable(route) else route

    @staticmethod
    async def _finish(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, reply: Reply) -> None:
        writer.write(reply.encode())
        await writer.drain()
        # Like the real server: half-close, then drain, so closing does not reset the connection under the reply.
        if writer.can_write_eof():
            writer.write_eof()
        try:
            await asyncio.wait_for(reader.read(65536), 0.2)
        except TimeoutError:
            pass
        writer.close()


def cleanup(directory: Path) -> None:
    shutil.rmtree(directory, ignore_errors=True)


class ThreadedFakeAdmin:
    """FakeAdmin on its own event loop thread, for code under test that runs on another loop (TestClient)."""

    def __init__(self, socket_path: Path) -> None:
        import threading

        self.fake = FakeAdmin(socket_path)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)

    def __enter__(self) -> FakeAdmin:
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self.fake.__aenter__(), self._loop).result(5)
        return self.fake

    def __exit__(self, *_: object) -> None:
        asyncio.run_coroutine_threadsafe(self.fake.__aexit__(), self._loop).result(5)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        self._loop.close()


# problem code -> the runtime's `last_reload.result`; `reload_in_progress` is not recorded (busy never ran).
_RESULTS = {
    "CONFIG_INVALID": "invalid",
    "RESTART_REQUIRED": "restart_required",
    "not_ready": "not_ready",
    "shutting_down": "shutting_down",
    "prepare_timeout": "timeout",
    "internal": "internal",
}


class FakeGateway:
    """Models gatewayd: status reports what the last successful reload loaded from the live file."""

    def __init__(self, fake: FakeAdmin, live: Path) -> None:
        self.fake, self.live = fake, live
        self.active_sha = hashlib.sha256(live.read_bytes()).hexdigest()
        self.generation = 1
        self.ready = True
        self.last_reload: dict[str, Any] | None = None
        self.reload_replies: list[Reply] = []  # scripted answers; empty means "load the file"
        fake.routes[("GET", "/health/live")] = Reply(200, {"live": True})
        fake.routes[("GET", "/health/ready")] = self.health_ready
        fake.routes[("GET", "/v1/status")] = lambda: Reply(200, self.status())
        fake.routes[("POST", "/v1/reload")] = self.reload

    def health_ready(self) -> Reply:
        if self.ready:
            return Reply(200, {"ready": True})
        # Real server: application/json (not problem+json) for the 503 readiness answer.
        return Reply(503, {"ready": False, "reasons": ["listeners_not_accepting"]}, content_type="application/json")

    def status(self) -> dict[str, Any]:
        return {
            "version": "0.0.0-fake",
            "generation": self.generation,
            "config_sha256": self.active_sha,
            "activated_at_ms": 0,
            "ready": self.ready,
            "shutting_down": False,
            "listeners": [],
            "retained_generations": [],
            "last_reload": self.last_reload,
            "capabilities": [],
        }

    def reload(self) -> Reply:
        if self.reload_replies:
            reply = self.reload_replies.pop(0)
            if reply.status == 200:  # a lost answer can still have been applied
                self._load()
            elif isinstance(reply.body, dict) and reply.body.get("code") in _RESULTS:
                self._record(_RESULTS[reply.body["code"]])
            return reply
        previous, changed = self._load()
        return Reply(200, {"generation": self.generation, "previous": previous, "changed": changed, "warnings": []})

    def _record(self, result: str) -> None:
        self.last_reload = {"at_ms": int(time.time() * 1000), "trigger": "admin", "result": result, "problems": []}

    def _load(self) -> tuple[int, bool]:
        previous = self.generation
        sha = hashlib.sha256(self.live.read_bytes()).hexdigest()
        changed = sha != self.active_sha  # the real runtime bumps the generation either way
        self.active_sha = sha
        self.generation += 1
        self._record("ok")
        return previous, changed
