"""The API key grammar, its verifier and the digest of a credential set (credentials design §4.2, §5.2).

Pure functions, no I/O. The node implements the same rules in `gateway-policy`; the vector file
`contracts/config/test-vectors/api-key-v1.json` is read by both sides, so the two cannot drift.

A key is `zgk1_` + 16 base32 characters (the lookup id, 10 bytes) + 52 base32 characters (the
secret, 32 bytes): RFC 4648 upper case, no padding, spare bits zero. The secret is generated here, shown
once and never stored: only `mac(verifier_key, lookup_id, secret)` is.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

PREFIX = "zgk1_"
LOOKUP_BYTES = 10
SECRET_BYTES = 32
MAC_BYTES = 32
VERIFIER_KEY_BYTES = 32
LABEL = b"zaaf-api-key-v1"
_LOOKUP_CHARS = 16
_SECRET_CHARS = 52
KEY_CHARS = len(PREFIX) + _LOOKUP_CHARS + _SECRET_CHARS  # 73


def b32encode(raw: bytes) -> str:
    return base64.b32encode(raw).decode().rstrip("=")


def b32decode(text: str, size: int) -> bytes | None:
    """`size` raw bytes from their upper-case, unpadded text; None for any other spelling (spare bits included)."""
    if len(text) != -(-size * 8 // 5) or not text.isascii() or text != text.upper():
        return None
    try:
        raw = base64.b32decode(text + "=" * (-len(text) % 8))
    except (binascii.Error, ValueError):
        return None
    return raw if len(raw) == size and b32encode(raw) == text else None


@dataclass(frozen=True, eq=False)
class NewKey:
    lookup_id: bytes
    secret: bytes = field(repr=False)

    @property
    def text(self) -> str:
        return format_key(self.lookup_id, self.secret)


def verifier_key_aad(set_id: uuid.UUID, key_set: str, version: int) -> bytes:
    """Binds a sealed verifier key to its deployment set, key set and version."""
    if not isinstance(set_id, uuid.UUID):
        raise TypeError("set_id must be a UUID")
    if not isinstance(version, int) or isinstance(version, bool):
        raise TypeError("version must be an int")
    return json.dumps(["verifier-key", str(set_id), key_set, version], separators=(",", ":")).encode()


def generate_verifier_key() -> bytes:
    return secrets.token_bytes(VERIFIER_KEY_BYTES)


def generate() -> NewKey:
    return NewKey(secrets.token_bytes(LOOKUP_BYTES), secrets.token_bytes(SECRET_BYTES))


def format_key(lookup_id: bytes, secret: bytes) -> str:
    return f"{PREFIX}{b32encode(lookup_id)}{b32encode(secret)}"


def parse(text: str) -> tuple[bytes, bytes] | None:
    if len(text) != KEY_CHARS or not text.startswith(PREFIX):
        return None
    lookup_id = b32decode(text[len(PREFIX) : len(PREFIX) + _LOOKUP_CHARS], LOOKUP_BYTES)
    secret = b32decode(text[len(PREFIX) + _LOOKUP_CHARS :], SECRET_BYTES)
    return (lookup_id, secret) if lookup_id is not None and secret is not None else None


def lookup_text(lookup_id: bytes) -> str:
    return b32encode(lookup_id)


def lookup_from_text(text: str) -> bytes | None:
    return b32decode(text, LOOKUP_BYTES)


def _require_length(name: str, value: bytes, size: int) -> None:
    if len(value) != size:
        raise ValueError(f"{name} must be {size} bytes")


def mac(verifier_key: bytes, lookup_id: bytes, secret: bytes) -> bytes:
    """Lengths match the node's: an empty or wrong-length input could never verify there."""
    _require_length("verifier key", verifier_key, VERIFIER_KEY_BYTES)
    _require_length("lookup id", lookup_id, LOOKUP_BYTES)
    _require_length("secret", secret, SECRET_BYTES)
    return hmac.new(verifier_key, LABEL + b"\x00" + lookup_id + secret, hashlib.sha256).digest()


@dataclass(frozen=True)
class DigestConsumer:
    id: str
    tenant: str
    scopes: tuple[str, ...]
    roles: tuple[str, ...]


@dataclass(frozen=True, eq=False)
class DigestCredential:
    lookup_id: bytes
    vk_version: int
    mac: bytes
    consumer: str
    expires_at: int


def _join(values: Iterable[str]) -> str:
    """`-` for no values, else `<byte length>:<value>` items joined by commas, over the sorted unique values
    (what the node holds), so no choice of values can make two different lists read the same."""
    items = sorted(set(values))
    return ",".join(f"{len(v.encode())}:{v}" for v in items) if items else "-"


join_claims = _join  # the same rule writes the scopes and roles of a client certificate set


def key_digest(verifier_key: bytes) -> bytes:
    """What a set digest holds of a verifier key: its SHA-256, never the key."""
    return hashlib.sha256(verifier_key).digest()


def set_digest(
    consumers: Iterable[DigestConsumer],
    key_digests: Mapping[int, bytes],
    credentials: Iterable[DigestCredential],
    tombstones: Mapping[bytes, int],
) -> bytes:
    """SHA-256 over the canonical text of a set, the rule the node applies to what it holds. Callers prune
    first: entries with `expires_at <= issued_at` (credentials) and `until <= issued_at` (tombstones) are not
    part of a set. Consumers sort by id, keys by version, credentials and tombstones by raw lookup id; the
    scopes and roles of a consumer are sorted and made unique, as the node does on receipt.
    `key_digests` maps a version to `key_digest(key)`, so a caller that caches a set never holds a key."""
    lines = ["zaaf-credential-set-v1"]
    for c in sorted(consumers, key=lambda c: c.id.encode()):
        lines.append(f"c {c.id} {c.tenant} {_join(c.scopes)} {_join(c.roles)}")
    for version in sorted(key_digests):
        lines.append(f"k {version} {key_digests[version].hex()}")
    for m in sorted(credentials, key=lambda m: m.lookup_id):
        lines.append(f"m {lookup_text(m.lookup_id)} {m.vk_version} {m.mac.hex()} {m.consumer} {m.expires_at}")
    for lookup_id, until in sorted(tombstones.items()):
        lines.append(f"t {lookup_text(lookup_id)} {until}")
    return hashlib.sha256(("\n".join(lines) + "\n").encode()).digest()
