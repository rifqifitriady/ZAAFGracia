"""The digest that binds a secret bundle to a snapshot (E2 spec 9.3). The node recomputes it from the bundle
it received (`envelope::secrets_digest`); both must give the shared vector
`contracts/config/test-vectors/secrets-sha256-v1.json`."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterable

from gateway_control.secret_keys import FileKeyWrap, KeyWrapError, Sealed


def secrets_sha256(lines: Iterable[tuple[str, str, bytes]]) -> bytes:
    """SHA-256 over the lines `"<secret_id> <version> <sha256 hex>\\n"` sorted by id; `b""` for no lines
    (a snapshot without secrets carries an empty field)."""
    ordered = sorted(lines, key=lambda line: line[0])
    if not ordered:
        return b""
    text = "".join(f"{secret_id} {version} {sha.hex()}\n" for secret_id, version, sha in ordered)
    return hashlib.sha256(text.encode()).digest()


def open_verified(key_wrap: FileKeyWrap, sealed: Sealed, *, aad: bytes, sha256: bytes) -> bytes:
    """The plaintext of a stored value, checked against the digest stored with it. `FileKeyWrap.open` proves
    the ciphertext is the one that was sealed under this identity; this also proves the bytes are the ones
    whose digest the revision pinned. Anything that opens a stored value for a bundle goes through here.
    Raises `KeyWrapError`, which carries no value."""
    value = key_wrap.open(sealed, aad=aad)
    if not hmac.compare_digest(hashlib.sha256(value).digest(), sha256):
        del value  # the frame stays in the traceback: it must not hold the plaintext of a value that failed
        raise KeyWrapError("the value does not match its stored digest")
    return value
