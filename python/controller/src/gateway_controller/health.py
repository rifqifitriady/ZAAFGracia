"""The plain-HTTP health and metrics endpoint (design section 15).

`GET /health/live` is 200 while the loop runs. `GET /health/ready` is 200, or 503 with `reasons[]`
from a closed list. `GET /metrics` is the Prometheus text. Nothing else is served, and no request
body is read.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable

READ_TIMEOUT_SECONDS = 5.0
MAX_HEAD_BYTES = 8192
MAX_CONNECTIONS = 64  # a probe is one short request; more than this at once is not a kubelet
# The closed list of readiness reasons. `crd_missing` carries the resource, as in
# `crd_missing:gateways`. The list also holds `class_claimed`, `ledger_unavailable` and `validator_unavailable`.
REASONS = (
    "api_unreachable",
    "crd_missing",
    "crd_version_unsupported",
    "rbac_denied",
    "unauthorized",
    "lease_missing",
    "informer_overflow",
    "informers_not_synced",
    "class_claimed",
    "ledger_unavailable",
    "validator_unavailable",
    "config_invalid",
    "internal_error",
)
STATUS_TEXT = {200: "OK", 404: "Not Found", 405: "Method Not Allowed", 503: "Service Unavailable"}


def _response(status: int, body: bytes, content_type: str) -> bytes:
    head = (
        f"HTTP/1.1 {status} {STATUS_TEXT[status]}\r\ncontent-type: {content_type}\r\ncontent-length: {len(body)}\r\n"
        "cache-control: no-store\r\nconnection: close\r\n\r\n"
    )
    return head.encode() + body


def _json(status: int, body: dict[str, object]) -> bytes:
    return _response(status, json.dumps(body, separators=(",", ":")).encode(), "application/json")


async def start(
    host: str,
    port: int,
    reasons: Callable[[], Awaitable[list[str]]],
    metrics: Callable[[], str],
) -> asyncio.Server:
    open_connections = 0

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal open_connections
        if open_connections >= MAX_CONNECTIONS:
            writer.close()  # no answer: nothing is read and nothing waits
            return
        open_connections += 1
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), READ_TIMEOUT_SECONDS)
            method, path, *_ = head[:MAX_HEAD_BYTES].decode("latin-1").split(" ", 2)
            if path not in ("/health/live", "/health/ready", "/metrics"):
                response = _json(404, {"code": "not_found"})
            elif method != "GET":
                response = _json(405, {"code": "method_not_allowed"})
            elif path == "/health/live":
                response = _json(200, {"status": "live"})
            elif path == "/metrics":
                response = _response(200, metrics().encode(), "text/plain; version=0.0.4; charset=utf-8")
            else:
                try:
                    found = await reasons()
                except Exception:  # noqa: BLE001 - a probe that cannot be answered is "not ready", never a closed socket
                    found = ["internal_error"]
                response = _json(503, {"status": "not_ready", "reasons": found}) if found else _json(200, {"status": "ready"})
            writer.write(response)
            await writer.drain()
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, ConnectionError):
            pass
        finally:
            open_connections -= 1
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    return await asyncio.start_server(handle, host, port, limit=MAX_HEAD_BYTES)
