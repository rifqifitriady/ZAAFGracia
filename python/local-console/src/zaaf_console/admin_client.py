"""A minimal HTTP/1.1 client for gatewayd's admin Unix socket (three fixed requests, no new dependency).

A new connection per call (gatewayd replaces the socket on restart). Each answer is capped at 1 MiB and
must be a JSON object. Errors carry `sent`: False means the request never reached gatewayd (safe to
treat as "nothing happened"), True means the outcome is unknown.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

CONNECT_TIMEOUT = 2.0
READ_TIMEOUT = 5.0
RELOAD_TIMEOUT = 45.0  # gatewayd: 30 s prepare + 5 s JWKS prefetch + margin; matches gatewayd reload's own 45 s client wait
RESPONSE_CAP = 1024 * 1024
_STATUS_LINE = re.compile(rb"^HTTP/1\.[01] ([2-5][0-9]{2})(?: [^\r\n]*)?$")  # no 1xx interim answers, no 6xx+
_HEADER_NAME = re.compile(rb"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")  # an RFC 9110 token: no space before the colon

AdminErrorKind = Literal["unreachable", "permission_denied", "timeout", "protocol"]


class AdminError(Exception):
    """The admin socket gave no usable answer. `str()` is safe to show (no paths)."""

    def __init__(self, kind: AdminErrorKind, message: str, *, sent: bool) -> None:
        super().__init__(message)
        self.kind = kind
        self.sent = sent


@dataclass(frozen=True)
class AdminResponse:
    status: int
    body: dict[str, Any]


class AdminClient:
    def __init__(
        self,
        socket_path: Path,
        *,
        connect_timeout: float = CONNECT_TIMEOUT,
        read_timeout: float = READ_TIMEOUT,
        reload_timeout: float = RELOAD_TIMEOUT,
        cap: int = RESPONSE_CAP,
    ) -> None:
        self._path = socket_path
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout
        self._reload_timeout = reload_timeout
        self._cap = cap

    async def ready(self) -> AdminResponse:
        return await self._request("GET", "/health/ready", self._read_timeout)

    async def status(self) -> AdminResponse:
        return await self._request("GET", "/v1/status", self._read_timeout)

    async def reload(self) -> AdminResponse:
        return await self._request("POST", "/v1/reload", self._reload_timeout)

    async def _request(self, method: str, target: str, timeout: float) -> AdminResponse:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self._path)), self._connect_timeout
            )
        except PermissionError as error:
            raise AdminError("permission_denied", "Permission denied on the admin socket.", sent=False) from error
        except (OSError, TimeoutError) as error:
            raise AdminError("unreachable", "The gateway admin socket is not answering.", sent=False) from error
        try:
            head = f"{method} {target} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
            try:
                writer.write(head.encode("ascii"))
                await asyncio.wait_for(writer.drain(), self._connect_timeout)
            except (OSError, TimeoutError) as error:
                raise AdminError("unreachable", "The gateway admin socket is not answering.", sent=False) from error
            try:
                raw = await asyncio.wait_for(self._read_capped(reader), timeout)
            except TimeoutError as error:
                raise AdminError("timeout", "The gateway did not answer in time.", sent=True) from error
            except OSError as error:
                raise AdminError("protocol", "The gateway closed the connection.", sent=True) from error
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
        return _parse(raw)

    async def _read_capped(self, reader: asyncio.StreamReader) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while chunk := await reader.read(64 * 1024):
            total += len(chunk)
            if total > self._cap:
                raise AdminError("protocol", "The gateway answer is too large.", sent=True)
            chunks.append(chunk)
        return b"".join(chunks)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not allowed in JSON")


def _protocol(message: str) -> AdminError:
    return AdminError("protocol", message, sent=True)


def _parse(raw: bytes) -> AdminResponse:
    """Parses one complete answer. gatewayd always sends `Content-Length` and never encodes or chunks."""
    head, separator, body = raw.partition(b"\r\n\r\n")
    if not separator:
        raise _protocol("The gateway answer is not HTTP.")
    lines = head.split(b"\r\n")
    match = _STATUS_LINE.match(lines[0])
    if match is None:
        raise _protocol("The gateway answer is not HTTP.")
    lengths: set[bytes] = set()
    for line in lines[1:]:
        name, colon, value = line.partition(b":")
        if not colon or _HEADER_NAME.match(name) is None:
            raise _protocol("The gateway answer is malformed.")
        name = name.lower()
        value = value.strip()
        if name == b"content-length":
            if not value.isdigit():  # bytes.isdigit is ASCII-only; empty and signed values fail
                raise _protocol("The gateway answer is malformed.")
            lengths.add(value)
        elif name == b"transfer-encoding":
            raise _protocol("The gateway answer uses unsupported framing.")
        elif name == b"content-encoding" and value.lower() != b"identity":
            raise _protocol("The gateway answer uses unsupported encoding.")
    if len(lengths) != 1:  # missing, or two different values
        raise _protocol("The gateway answer is malformed.")
    length = next(iter(lengths)).lstrip(b"0") or b"0"
    # Compared as digits, never converted when longer than the cap: `int()` refuses more than 4300 digits.
    if len(length) > len(str(RESPONSE_CAP)) or int(length) != len(body):
        raise _protocol("The gateway answer was cut short.")
    try:
        payload = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:  # RecursionError: absurdly nested input
        raise _protocol("The gateway answer is not JSON.") from error
    if not isinstance(payload, dict):
        raise _protocol("The gateway answer is not a JSON object.")
    return AdminResponse(int(match.group(1)), payload)
