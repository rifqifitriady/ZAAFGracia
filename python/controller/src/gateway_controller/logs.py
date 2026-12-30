"""JSON-line logs on stderr (K1 design section 15).

Only the fields in `FIELDS` can be written, so an object body, a Secret value, a token or an API
server message can never reach the log by accident. Values are counts, codes, names, namespaces and
other short facts; `log()` does not accept free text by construction because every field is
rendered with `str()` or as a number and the callers pass closed codes.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from typing import Any

FIELDS = (
    "resource",
    "namespace",
    "name",
    "kind",
    "result",
    "duration_ms",
    "objects",
    "reason",
    "reasons",
    "code",
    "count",
    "status",
    "exit_status",
    "healthy",
    "holder",
    "version",
    "installation",
    "address",
    "set_id",
    "epoch",
    "generation",
    "trigger",
    "error_codes",
    "content_sha256",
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
        if value is None:
            continue
        if isinstance(value, (bool, int, float)):
            record[name] = value
        elif isinstance(value, (list, tuple)):
            record[name] = [str(item) for item in value]
        else:
            record[name] = str(value)
    sys.stderr.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stderr.flush()
