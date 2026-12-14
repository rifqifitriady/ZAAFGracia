"""JSON-line logs on stderr (spec §9).

Only the fields in `FIELDS` can be written, so a request or response body, the Authorization header,
a token, the DSN or gatewayd output can never reach the log by accident.
"""

from __future__ import annotations

import json
import sys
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
            record[name] = value if isinstance(value, (bool, int, float)) else str(value)
    sys.stderr.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stderr.flush()
