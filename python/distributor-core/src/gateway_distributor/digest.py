"""The digest that binds a secret bundle to a snapshot (E2 spec 9.3). The node recomputes it from the bundle
it received (`envelope::secrets_digest`); both must give the shared vector
`contracts/config/test-vectors/secrets-sha256-v1.json`."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable


def secrets_sha256(lines: Iterable[tuple[str, str, bytes]]) -> bytes:
    """SHA-256 over the lines `"<secret_id> <version> <sha256 hex>\\n"` sorted by id; `b""` for no lines
    (a snapshot without secrets carries an empty field)."""
    ordered = sorted(lines, key=lambda line: line[0])
    if not ordered:
        return b""
    text = "".join(f"{secret_id} {version} {sha.hex()}\n" for secret_id, version, sha in ordered)
    return hashlib.sha256(text.encode()).digest()
