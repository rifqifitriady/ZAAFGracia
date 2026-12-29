"""JSON-line logs on stderr (spec §9).

Only the fields in `FIELDS` can be written, so a request or response body, the Authorization header,
a token, the DSN or gatewayd output can never reach the log by accident.

`library_logs_as_json()` routes the `logging` records of libraries (uvicorn, psycopg.pool, asyncio,
Python warnings) through `log()` while `serve` runs. A record's message is always dropped: libpq
messages carry the database host, socket, port and role, and uvicorn's carry addresses and
tracebacks. Only a fixed event name, the level and the logger name (plus an exception class) remain.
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
    "method",
    "route",
    "status",
    "duration_ms",
    "actor",
    "set_id",
    "code",
    "reason",
    "exit_status",
    # C2 distributor
    "node_id",
    "serial",
    "peer",
    "snapshot_id",
    "generation",
    "epoch",
    "error_codes",
    "count",
    "port",
    # C3 rollouts
    "rollout_id",
    "mode",
    "state",
    "target_generation",
    "cohort_size",
    "from",
    "to",
    "open",
    # E2a secrets (ids and versions only, never a value)
    "secret_id",
    "secret_version",
    # E2b2 credentials (ids only, never a key)
    "key_set",
    "credential_id",
)


def log(event: str, *, level: str = "info", **fields: Any) -> None:
    unknown = sorted(set(fields) - set(FIELDS))
    if unknown:
        raise TypeError(f"log field not allowed: {unknown[0]}")
    record: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "level": level,
        "event": event,
    }
    for name in FIELDS:
        value = fields.get(name)
        if value is not None:
            if isinstance(value, (bool, int, float)):
                record[name] = value
            elif isinstance(value, (list, tuple)):
                record[name] = [str(item) for item in value]
            else:
                record[name] = str(value)
    sys.stderr.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stderr.flush()


# (logger, start of the record's format string) -> event. The format string is library code, never
# data; anything not listed is `library_log`.
LIBRARY_EVENTS: tuple[tuple[str, str, str], ...] = (
    ("uvicorn.error", "Started server process", "server_started"),
    ("uvicorn.error", "Waiting for application startup", "startup_waiting"),
    ("uvicorn.error", "Application startup complete", "startup_complete"),
    ("uvicorn.error", "Application startup failed", "startup_failed"),
    ("uvicorn.error", "Uvicorn running on", "listening"),
    ("uvicorn.error", "Shutting down", "shutting_down"),
    ("uvicorn.error", "Waiting for application shutdown", "shutdown_waiting"),
    ("uvicorn.error", "Application shutdown complete", "shutdown_complete"),
    ("uvicorn.error", "Application shutdown failed", "shutdown_failed"),
    ("uvicorn.error", "Finished server process", "server_stopped"),
    ("psycopg.pool", "error connecting in", "database_connect_failed"),
    ("psycopg.pool", "discarding broken connection", "database_connection_discarded"),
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
        error = record.exc_info[1] if record.exc_info else record.msg if isinstance(record.msg, BaseException) else None
        reason = f"{record.name}:{type(error).__name__}" if error is not None else record.name
        try:
            log(event, level=_level(record.levelno), reason=reason)
        except Exception:  # noqa: BLE001 - a log line must never take the server down
            pass


@contextmanager
def library_logs_as_json() -> Iterator[None]:
    """Routes library logging through `log()` for the duration of the block, then restores it.

    Root at WARNING keeps psycopg.pool's per-connection INFO records out; uvicorn.error at INFO
    keeps the server's start, listen and stop events. The uvicorn access log stays off (`serve`
    passes `access_log=False`): the `request` event is the only request log (spec §9).
    """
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
