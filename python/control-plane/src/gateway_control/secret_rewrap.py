"""Key rotation of stored secrets and verifier keys (E2 spec 9.8): every version's data key is wrapped again under the
active key-encryption key. The value ciphertext is not touched and not decrypted: the command needs
the old key to unwrap a data key and the new key to wrap it, and reads no secret value. Each version
is one statement guarded by the key id it was read with, so two runs at once, or a run during a
write, cannot overwrite each other's work. The connection is in autocommit mode, so every version is
committed on its own: a run that is interrupted leaves the versions it finished under the new key, and
running it again does the rest (it selects the versions whose `kek_id` is not the active one), which makes
the command idempotent."""

from __future__ import annotations

from dataclasses import dataclass, field

import psycopg

from gateway_control.secret_keys import FileKeyWrap, KeyWrapError, Sealed

# Everything sealed under a key-encryption key: secret values and the verifier keys of key sets.
# `(table, columns that identify a row)`; both tables hold `wrapped_key`, `wrap_nonce` and `kek_id`.
_TABLES = (
    ("secret_versions", ("set_id", "secret_id", "version")),
    ("verifier_keys", ("set_id", "key_set", "vk_version")),
)


@dataclass
class RewrapResult:
    current: int = 0  # versions already under the active key
    rewrapped: int = 0  # changed (with `dry_run`: that would be changed)
    failed: int = 0  # the key they name is not configured, or their wrapping does not open
    failed_keys: set[str] = field(default_factory=set)  # ids of the keys that failed: the one a stored wrapping names, or the active one (an id is not secret)


def _rewrap_table(
    conn: psycopg.Connection, key_wrap: FileKeyWrap, table: str, columns: tuple[str, ...], result: RewrapResult, *, dry_run: bool, batch: int
) -> None:
    names = ", ".join(columns)
    row = conn.execute(f"SELECT count(*) FROM {table} WHERE kek_id = %s", (key_wrap.active,)).fetchone()
    result.current += int(row[0]) if row else 0
    page_sql = f"SELECT {names}, wrapped_key, wrap_nonce, kek_id FROM {table} WHERE kek_id <> %s {{after}} ORDER BY {names} LIMIT %s"
    update_sql = (
        f"UPDATE {table} SET wrapped_key = %s, wrap_nonce = %s, kek_id = %s WHERE "
        + " AND ".join(f"{c} = %s" for c in columns)
        + " AND kek_id = %s"
    )
    after: tuple[object, ...] | None = None
    while True:
        if after is None:
            page = conn.execute(page_sql.format(after=""), (key_wrap.active, batch)).fetchall()
        else:
            page = conn.execute(page_sql.format(after=f"AND ({names}) > ({', '.join(['%s'] * len(columns))})"), (key_wrap.active, *after, batch)).fetchall()
        if not page:
            return
        for record in page:
            identity, (wrapped, wrap_nonce, kek_id) = tuple(record[: len(columns)]), record[len(columns) :]
            after = identity
            # Moving a data key needs neither the value nor its nonce, so a page does not read them.
            sealed = Sealed(b"", b"", bytes(wrapped), bytes(wrap_nonce), kek_id)
            try:
                new = key_wrap.rewrap(sealed)
            except KeyWrapError:
                result.failed += 1
                result.failed_keys.add(kek_id)  # the key the stored wrapping names: missing, or the wrong bytes
                continue
            try:
                key_wrap.rewrap(new)  # the new wrapping must open under the new key before it replaces the old one
            except KeyWrapError:
                result.failed += 1
                result.failed_keys.add(key_wrap.active)
                continue
            if not dry_run:
                changed = conn.execute(update_sql, (new.wrapped_key, new.wrap_nonce, new.kek_id, *identity, kek_id)).rowcount
                if changed == 0:
                    continue  # another run moved it first
            result.rewrapped += 1


def rewrap_all(conn: psycopg.Connection, key_wrap: FileKeyWrap, *, dry_run: bool = False, batch: int = 100) -> RewrapResult:
    """`conn` is a synchronous connection in autocommit mode (the one `cli._connect` makes)."""
    result = RewrapResult()
    for table, columns in _TABLES:
        _rewrap_table(conn, key_wrap, table, columns, result, dry_run=dry_run, batch=batch)
    return result
