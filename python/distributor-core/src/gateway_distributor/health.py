"""The distributor's plain-HTTP health endpoint (C2 spec §7.1): `GET /health/live` 200, and
`GET /health/ready` 200 or 503 with the `reasons[]` the host supplies (the control plane's are
`database_unavailable` and `listen_unavailable`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable

READ_TIMEOUT_SECONDS = 5.0
MAX_HEAD_BYTES = 8192


def _response(status: int, body: dict[str, object]) -> bytes:
    payload = json.dumps(body, separators=(",", ":")).encode()
    reason = {200: "OK", 404: "Not Found", 405: "Method Not Allowed", 503: "Service Unavailable"}[status]
    head = (
        f"HTTP/1.1 {status} {reason}\r\ncontent-type: application/json\r\ncontent-length: {len(payload)}\r\n"
        "cache-control: no-store\r\nconnection: close\r\n\r\n"
    )
    return head.encode() + payload


async def start(host: str, port: int, reasons: Callable[[], Awaitable[list[str]]]) -> asyncio.Server:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), READ_TIMEOUT_SECONDS)
            method, path, *_ = head[:MAX_HEAD_BYTES].decode("latin-1").split(" ", 2)
            if path not in ("/health/live", "/health/ready"):
                response = _response(404, {"code": "not_found"})
            elif method != "GET":
                response = _response(405, {"code": "method_not_allowed"})
            elif path == "/health/live":
                response = _response(200, {"status": "live"})
            else:
                found = await reasons()
                response = _response(503, {"status": "not_ready", "reasons": found}) if found else _response(200, {"status": "ready"})
            writer.write(response)
            await writer.drain()
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, ConnectionError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    return await asyncio.start_server(handle, host, port, limit=MAX_HEAD_BYTES)
