"""Key rotation of stored secrets (E2 spec 9.8): every version's data key is wrapped again under the
active key-encryption key. The value ciphertext is not touched and not decrypted: the command needs
the old key to unwrap a data key and the new key to wrap it, and reads no secret value. Each version
is one statement guarded by the key id it was read with, so two runs at once, or a run during a
write, cannot overwrite each other's work. The connection is in autocommit mode, so every version is
committed on its own: a run that is interrupted leaves the versions it finished under the new key, and
running it again does the rest (it selects the versions whose `kek_id` is not the active one), which makes
the command idempotent."""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from gateway_control.secret_keys import FileKeyWrap, KeyWrapError, Sealed

_PAGE = """SELECT set_id, secret_id, version, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id
           FROM secret_versions WHERE kek_id <> %s {after} ORDER BY set_id, secret_id, version LIMIT %s"""


@dataclass
class RewrapResult:
    current: int = 0  # versions already under the active key
    rewrapped: int = 0  # changed (with `dry_run`: that would be changed)
    failed: int = 0  # the key they name is not configured, or their wrapping does not open


def rewrap_all(conn: psycopg.Connection, key_wrap: FileKeyWrap, *, dry_run: bool = False, batch: int = 100) -> RewrapResult:
    """`conn` is a synchronous connection in autocommit mode (the one `cli._connect` makes)."""
    row = conn.execute("SELECT count(*) FROM secret_versions WHERE kek_id = %s", (key_wrap.active,)).fetchone()
    result = RewrapResult(current=int(row[0]) if row else 0)
    after: tuple[object, str, int] | None = None
    while True:
        if after is None:
            page = conn.execute(_PAGE.format(after=""), (key_wrap.active, batch)).fetchall()
        else:
            page = conn.execute(
                _PAGE.format(after="AND (set_id, secret_id, version) > (%s, %s, %s)"), (key_wrap.active, *after, batch)
            ).fetchall()
        if not page:
            return result
        for set_id, secret_id, version, ciphertext, nonce, wrapped, wrap_nonce, kek_id in page:
            after = (set_id, secret_id, version)
            sealed = Sealed(bytes(ciphertext), bytes(nonce), bytes(wrapped), bytes(wrap_nonce), kek_id)
            try:
                new = key_wrap.rewrap(sealed)
            except KeyWrapError:
                result.failed += 1
                continue
            if not dry_run:
                changed = conn.execute(
                    """UPDATE secret_versions SET wrapped_key = %s, wrap_nonce = %s, kek_id = %s
                       WHERE set_id = %s AND secret_id = %s AND version = %s AND kek_id = %s""",
                    (new.wrapped_key, new.wrap_nonce, new.kek_id, set_id, secret_id, version, kek_id),
                ).rowcount
                if changed == 0:
                    continue  # another run moved it first
            result.rewrapped += 1
