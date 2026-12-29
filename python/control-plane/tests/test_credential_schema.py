"""The tables of migration 0005: what a row may still change, the cap and the held reason."""

from __future__ import annotations

from collections.abc import Iterator

import psycopg
import pytest

SET = "00000000-0000-0000-0000-0000000000a1"


@pytest.fixture
def conn(database: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(database, autocommit=True) as connection:
        connection.execute("INSERT INTO deployment_sets (id, name) VALUES (%s, 'schema-test') ON CONFLICT DO NOTHING", (SET,))
        connection.execute("INSERT INTO key_sets (set_id, id, kind, created_by) VALUES (%s, 'partners', 'api_key', 'test') ON CONFLICT DO NOTHING", (SET,))
        connection.execute(
            """INSERT INTO verifier_keys (set_id, key_set, vk_version, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id)
               VALUES (%s, 'partners', 1, %s, %s, %s, %s, 'kek-1') ON CONFLICT DO NOTHING""",
            (SET, b"\0" * 48, b"\0" * 12, b"\0" * 48, b"\0" * 12),
        )
        connection.execute("INSERT INTO consumers (set_id, key_set, id, created_by) VALUES (%s, 'partners', 'acme', 'test') ON CONFLICT DO NOTHING", (SET,))
        yield connection


def add(conn: psycopg.Connection, n: int, expires: str = "now() + interval '1 day'") -> None:
    conn.execute(
        f"""INSERT INTO credentials (set_id, key_set, lookup_id, consumer, vk_version, mac, created_by, expires_at)
            VALUES (%s, 'partners', %s, 'acme', 1, %s, 'test', {expires})""",
        (SET, n.to_bytes(10, "big"), b"\x01" * 32),
    )


def test_a_credential_can_only_be_shortened_and_revoked(conn: psycopg.Connection) -> None:
    add(conn, 1)
    conn.execute("UPDATE credentials SET expires_at = expires_at - interval '1 hour' WHERE lookup_id = %s", ((1).to_bytes(10, "big"),))
    with pytest.raises(psycopg.errors.RestrictViolation, match="shortened"):
        conn.execute("UPDATE credentials SET expires_at = expires_at + interval '2 days'")
    with pytest.raises(psycopg.errors.RestrictViolation, match="only expires_at"):
        conn.execute("UPDATE credentials SET mac = %s", (b"\x02" * 32,))
    conn.execute("UPDATE credentials SET revoked_at = now(), revoked_by = 'tester'")
    with pytest.raises(psycopg.errors.RestrictViolation, match="final"):
        conn.execute("UPDATE credentials SET revoked_at = NULL, revoked_by = NULL")
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("DELETE FROM credentials")


def test_the_set_is_capped_at_10000_credentials_and_tombstones(conn: psycopg.Connection) -> None:
    conn.execute(
        """INSERT INTO credentials (set_id, key_set, lookup_id, consumer, vk_version, mac, created_by, expires_at)
           SELECT %s, 'partners', substring(int8send(g::bigint) FROM 1 FOR 8) || '\\x0000'::bytea, 'acme', 1, %s, 'test', now() + interval '1 day'
           FROM generate_series(1, 10000) AS g""",
        (SET, b"\x01" * 32),
    )
    with pytest.raises(psycopg.errors.CheckViolation, match="credential_set_full"):
        add(conn, 20_000)


def test_a_verifier_key_only_retires_or_is_rewrapped(conn: psycopg.Connection) -> None:
    conn.execute("UPDATE verifier_keys SET wrap_nonce = %s, kek_id = 'kek-2'", (b"\x05" * 12,))
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("UPDATE verifier_keys SET ciphertext = %s", (b"\x07" * 48,))
    conn.execute("UPDATE verifier_keys SET retired_at = now()")
    with pytest.raises(psycopg.errors.RestrictViolation, match="final"):
        conn.execute("UPDATE verifier_keys SET retired_at = NULL")
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("DELETE FROM verifier_keys")


def test_consumer_limits_are_repeated_in_the_table(conn: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO consumers (set_id, key_set, id, scopes, created_by) VALUES (%s, 'partners', 'many', %s, 't')", (SET, [f"s{i}" for i in range(9)]))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO consumers (set_id, key_set, id, scopes, created_by) VALUES (%s, 'partners', 'wide', %s, 't')", (SET, ["x" * 70] * 8))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO consumers (set_id, key_set, id, created_by) VALUES (%s, 'partners', 'Bad_Id', 't')", (SET,))


def test_a_node_can_be_held_for_credentials(conn: psycopg.Connection) -> None:
    conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('n-1', %s, 't', 't') ON CONFLICT DO NOTHING", (SET,))
    conn.execute("INSERT INTO node_status (node_id) VALUES ('n-1') ON CONFLICT DO NOTHING")
    conn.execute("UPDATE node_status SET held_reason = 'credentials_pending' WHERE node_id = 'n-1'")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE node_status SET held_reason = 'nonsense' WHERE node_id = 'n-1'")
