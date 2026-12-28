"""JSON-line logs on stderr for the core's events (stream opened, refused, closed; snapshot sent or
held; apply result). The format is the control plane's (`gateway_control.logs`): one object per line
with `ts`, `level`, `event` and the fields below, in the control plane's order. Only these fields can be written, so a document,
a secret value or a node-supplied message can never reach the log by accident."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from typing import Any

# The order is the control plane's (`gateway_control.logs.FIELDS`), so both writers print the same line for
# the same event; `python/control-plane/tests/test_core_log_format.py` checks it.
FIELDS = (
    "status",
    "set_id",
    "code",
    "reason",
    "node_id",
    "serial",
    "peer",
    "snapshot_id",
    "error_codes",
    "port",
    # Secrets (ids and versions only, never a value)
    "secret_id",
    "secret_version",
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
