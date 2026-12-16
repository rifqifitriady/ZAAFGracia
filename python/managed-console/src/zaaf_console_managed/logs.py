"""JSON-line logs on stderr. Only the fields in `FIELDS` can be written, so a token, a cookie, an
authorization code, a `state`, a client secret or a request or response body can never reach the log
by accident (spec §17.3). The access log is off: the `request` event is the only request log.

`library_logs_as_json()` routes the `logging` records of libraries (uvicorn, asyncio, Python
warnings) through `log()` while the server runs. A record's message is always dropped: it may carry
addresses, URLs or tracebacks.
"""

from __future__ import annotations

import json
import logging
import sys
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

FIELDS = (
    "request_id",
    "upstream_request_id",
    "method",
    "route",
    "status",
    "duration_ms",
    "subject",
    "set_id",
    "code",
    "reason",
)
MAX_VALUE_CHARS = 256


def log(event: str, *, level: str = "info", **fields: Any) -> None:
    unknown = sorted(set(fields) - set(FIELDS))
    if unknown:
        raise TypeError(f"log field not allowed: {unknown[0]}")
    if "?" in str(fields.get("route") or ""):
        raise TypeError("log field route must be a route template, not a path with a query")
    record: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "level": level,
        "event": event,
    }
    for name in FIELDS:
        value = fields.get(name)
        if value is not None:
            record[name] = value if isinstance(value, (bool, int, float)) else str(value)[:MAX_VALUE_CHARS]
    sys.stderr.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stderr.flush()


LIBRARY_EVENTS: tuple[tuple[str, str, str], ...] = (
    ("uvicorn.error", "Started server process", "server_started"),
    ("uvicorn.error", "Application startup complete", "startup_complete"),
    ("uvicorn.error", "Uvicorn running on", "listening"),
    ("uvicorn.error", "Shutting down", "shutting_down"),
    ("uvicorn.error", "Finished server process", "server_stopped"),
)


def _level(levelno: int) -> str:
    if levelno >= logging.ERROR:
        return "error"
    if levelno >= logging.WARNING:
        return "warn"
    return "info" if levelno >= logging.INFO else "debug"


class _LibraryHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        template = record.msg if isinstance(record.msg, str) else ""
        event = next(
            (event for name, prefix, event in LIBRARY_EVENTS if record.name == name and template.startswith(prefix)),
            "library_log",
        )
        error = record.exc_info[1] if record.exc_info else None
        reason = f"{record.name}:{type(error).__name__}" if error is not None else record.name
        try:
            log(event, level=_level(record.levelno), reason=reason)
        except Exception:  # noqa: BLE001 - a log line must never take the server down
            pass


@contextmanager
def library_logs_as_json() -> Iterator[None]:
    root, server = logging.getLogger(), logging.getLogger("uvicorn.error")
    handler = _LibraryHandler(logging.INFO)
    saved = (root.level, server.level, warnings.showwarning)
    root.addHandler(handler)
    root.setLevel(logging.WARNING)
    server.setLevel(logging.INFO)
    logging.captureWarnings(True)
    try:
        yield
    finally:
        logging.captureWarnings(False)
        warnings.showwarning = saved[2]
        server.setLevel(saved[1])
        root.setLevel(saved[0])
        root.removeHandler(handler)
