"""The tables of migration 0005: what a row may still change, the limits, the cap and the held reason."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator

import psycopg
import pytest

SET = "00000000-0000-0000-0000-0000000000a1"
OTHER_SET = "00000000-0000-0000-0000-0000000000b2"
LIVE = "now() + interval '1 day'"
GONE = "now() - interval '1 day'"
VK = (b"\0" * 48, b"\0" * 12, b"\0" * 48, b"\0" * 12)


@pytest.fixture
def conn(database: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(database, autocommit=True) as connection:
        for set_id, name in ((SET, "schema-test"), (OTHER_SET, "schema-other")):
            connection.execute("INSERT INTO deployment_sets (id, name) VALUES (%s, %s)", (set_id, name))
        for set_id, key_set, consumer in ((SET, "partners", "acme"), (SET, "second", "beta"), (OTHER_SET, "other", "acme-b")):
            connection.execute("INSERT INTO key_sets (set_id, id, kind, created_by) VALUES (%s, %s, 'api_key', 'test')", (set_id, key_set))
            connection.execute(
                """INSERT INTO verifier_keys (set_id, key_set, vk_version, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id)
                   VALUES (%s, %s, 1, %s, %s, %s, %s, 'kek-1')""",
                (set_id, key_set, *VK),
            )
            connection.execute("INSERT INTO consumers (set_id, key_set, id, created_by) VALUES (%s, %s, %s, 'test')", (set_id, key_set, consumer))
        yield connection


def add(conn: psycopg.Connection, n: int, expires: str = LIVE) -> None:
    conn.execute(
        f"""INSERT INTO credentials (set_id, key_set, lookup_id, consumer, vk_version, mac, created_by, expires_at)
            VALUES (%s, 'partners', %s, 'acme', 1, %s, 'test', {expires})""",
        (SET, n.to_bytes(10, "big"), b"\x01" * 32),
    )


def fill(conn: psycopg.Connection, count: int, first: int = 1, expires: str = LIVE, key_set: str = "partners", consumer: str = "acme") -> None:
    """Inserts `count` credentials with lookup ids first, first + 1, ... in one statement."""
    conn.execute(
        f"""INSERT INTO credentials (set_id, key_set, lookup_id, consumer, vk_version, mac, created_by, expires_at)
            SELECT %s, %s, substring(int8send(g::bigint) FROM 1 FOR 8) || '\\x0000'::bytea, %s, 1, %s, 'test', {expires}
            FROM generate_series(%s::bigint, %s::bigint) AS g""",
        (SET, key_set, consumer, b"\x01" * 32, first, first + count - 1),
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
    fill(conn, 10000)
    with pytest.raises(psycopg.errors.CheckViolation, match="credential_set_full"):
        add(conn, 20_000)


def test_expired_credentials_are_not_counted_by_the_cap(conn: psycopg.Connection) -> None:
    fill(conn, 9999)
    fill(conn, 50, first=100_000, expires=GONE)
    add(conn, 20_000)
    with pytest.raises(psycopg.errors.CheckViolation, match="credential_set_full"):
        add(conn, 20_001)


def test_a_revoked_credential_keeps_its_slot_until_it_expires(conn: psycopg.Connection) -> None:
    fill(conn, 9999)
    conn.execute("UPDATE credentials SET revoked_at = now(), revoked_by = 'tester' WHERE lookup_id = %s", ((1).to_bytes(8, "big") + b"\0\0",))
    add(conn, 20_000)
    with pytest.raises(psycopg.errors.CheckViolation, match="credential_set_full"):
        add(conn, 20_001)


def test_the_cap_counts_one_key_set_at_a_time(conn: psycopg.Connection) -> None:
    fill(conn, 10000)
    conn.execute(
        """INSERT INTO credentials (set_id, key_set, lookup_id, consumer, vk_version, mac, created_by, expires_at)
           VALUES (%s, 'second', %s, 'beta', 1, %s, 'test', now() + interval '1 day')""",
        (SET, b"\x09" * 10, b"\x01" * 32),
    )


def test_two_concurrent_inserts_at_the_cap_cannot_both_pass(conn: psycopg.Connection, database: str) -> None:
    fill(conn, 9999)
    outcomes: list[str] = []

    def second_insert() -> None:
        with psycopg.connect(database, autocommit=True) as other:
            try:
                add(other, 20_002)
                outcomes.append("inserted")
            except psycopg.errors.CheckViolation:
                outcomes.append("full")

    with psycopg.connect(database) as first:
        add(first, 20_001)  # not committed yet: holds the key set row
        worker = threading.Thread(target=second_insert)
        worker.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            waiting = conn.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'").fetchone()
            if waiting and waiting[0] == 1:
                break
            time.sleep(0.02)
        else:
            pytest.fail("the second insert did not wait for the first")
        first.commit()
    worker.join(timeout=10)
    assert outcomes == ["full"]
    row = conn.execute("SELECT count(*) FROM credentials").fetchone()
    assert row is not None and row[0] == 10000


def test_a_verifier_key_only_retires_or_is_rewrapped(conn: psycopg.Connection) -> None:
    conn.execute("UPDATE verifier_keys SET wrap_nonce = %s, kek_id = 'kek-2'", (b"\x05" * 12,))
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("UPDATE verifier_keys SET ciphertext = %s", (b"\x07" * 48,))
    conn.execute("UPDATE verifier_keys SET retired_at = now()")
    with pytest.raises(psycopg.errors.RestrictViolation, match="final"):
        conn.execute("UPDATE verifier_keys SET retired_at = NULL")
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("DELETE FROM verifier_keys")


def test_a_node_can_be_held_for_credentials(conn: psycopg.Connection) -> None:
    conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('n-1', %s, 't', 't')", (SET,))
    conn.execute("INSERT INTO node_status (node_id) VALUES ('n-1')")
    conn.execute("UPDATE node_status SET held_reason = 'credentials_pending' WHERE node_id = 'n-1'")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE node_status SET held_reason = 'nonsense' WHERE node_id = 'n-1'")


# --- consumer scopes and roles: each element is 1..32 bytes of visible ASCII ------------------------

BAD_CLAIMS = [
    pytest.param([""], id="empty"),
    pytest.param(["a b"], id="space"),
    pytest.param([" "], id="only-a-space"),
    pytest.param(["ok", None], id="null-element"),
    pytest.param(["caf\u00e9"], id="non-ascii"),
    pytest.param(["\u00e9" * 16], id="32-bytes-of-non-ascii"),
    pytest.param(["x" * 33], id="33-bytes"),
    pytest.param(["tab\t"], id="control-character"),
    pytest.param(["del\x7f"], id="delete-character"),
    pytest.param(["line\n"], id="newline"),
]


@pytest.mark.parametrize("column", ["scopes", "roles"])
@pytest.mark.parametrize("claims", BAD_CLAIMS)
def test_a_consumer_claim_outside_the_node_rule_is_refused(conn: psycopg.Connection, column: str, claims: list[str | None]) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(f"INSERT INTO consumers (set_id, key_set, id, {column}, created_by) VALUES (%s, 'partners', 'odd', %s::text[], 't')", (SET, claims))


@pytest.mark.parametrize("column", ["scopes", "roles"])
@pytest.mark.parametrize("claims", [["x" * 32], ["!", "~", "a:b/c-d_e.f"], ["x" * 32] * 8, []], ids=["32-bytes", "edge-characters", "eight-of-32", "none"])
def test_a_consumer_claim_inside_the_node_rule_is_kept(conn: psycopg.Connection, column: str, claims: list[str]) -> None:
    conn.execute(f"INSERT INTO consumers (set_id, key_set, id, {column}, created_by) VALUES (%s, 'partners', 'fine', %s::text[], 't')", (SET, claims))
    row = conn.execute(f"SELECT {column} FROM consumers WHERE id = 'fine'").fetchone()
    assert row is not None and row[0] == claims


def test_an_update_cannot_smuggle_in_a_bad_claim(conn: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE consumers SET roles = ARRAY['fine', ''] WHERE id = 'acme'")


# --- node_credential_status is scoped to the node's own set and to a real key set -------------------


def test_node_credential_status_follows_the_node_and_its_key_set(conn: psycopg.Connection) -> None:
    conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('n-1', %s, 't', 't')", (SET,))
    insert = "INSERT INTO node_credential_status (set_id, node_id, key_set, epoch, generation, result) VALUES (%s, 'n-1', %s, 1, 1, 'ack')"
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute(insert, (OTHER_SET, "other"))  # the node belongs to the other set
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute(insert, (SET, "other"))  # a key set of another deployment set
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute(insert, (SET, "ghost"))  # no such key set
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute(
            "INSERT INTO node_credential_status (set_id, node_id, key_set, epoch, generation, result) VALUES (%s, 'n-9', 'partners', 1, 1, 'ack')",
            (SET,),
        )  # no such node
    conn.execute(insert, (SET, "partners"))
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute("UPDATE node_credential_status SET key_set = 'ghost'")
    conn.execute("DELETE FROM node_identities WHERE node_id = 'n-1'")
    row = conn.execute("SELECT count(*) FROM node_credential_status").fetchone()
    assert row is not None and row[0] == 0


# --- the remaining table constraints -------------------------------------------------------------------

CRED = "INSERT INTO credentials (set_id, key_set, lookup_id, consumer, vk_version, mac, created_by, expires_at{extra}) VALUES (%s, %s, %s, %s, %s, %s, 'test', now() + interval '1 day'{values})"
ID1 = b"\x01" * 10
MAC = b"\x01" * 32


def credential(key_set: str = "partners", consumer: str = "acme", vk_version: int = 1, lookup: bytes = b"\x07" * 10, mac: bytes = MAC, set_id: str = SET) -> tuple[str, tuple[object, ...]]:
    return CRED.format(extra="", values=""), (set_id, key_set, lookup, consumer, vk_version, mac)


def verifier(version: int = 2, key_set: str = "partners", ciphertext: bytes = VK[0], nonce: bytes = VK[1], wrapped: bytes = VK[2], wrap_nonce: bytes = VK[3], kek: str = "kek-1") -> tuple[str, tuple[object, ...]]:
    return (
        "INSERT INTO verifier_keys (set_id, key_set, vk_version, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (SET, key_set, version, ciphertext, nonce, wrapped, wrap_nonce, kek),
    )


def key_set(**columns: object) -> tuple[str, tuple[object, ...]]:
    values = {"set_id": SET, "id": "extra", "kind": "api_key", "created_by": "test", **columns}
    names = ", ".join(values)
    return f"INSERT INTO key_sets ({names}) VALUES ({', '.join(['%s'] * len(values))})", tuple(values.values())


def consumer(**columns: object) -> tuple[str, tuple[object, ...]]:
    values = {"set_id": SET, "key_set": "partners", "id": "extra", "created_by": "test", **columns}
    return f"INSERT INTO consumers ({', '.join(values)}) VALUES ({', '.join(['%s'] * len(values))})", tuple(values.values())


def change(generation: int = 2, seq: int = 0, op: str = "revoke", ref: str = "abc", key_set: str = "partners") -> tuple[str, tuple[object, ...]]:
    return (
        "INSERT INTO credential_changes (set_id, key_set, generation, seq, op, ref) VALUES (%s, %s, %s, %s, %s, %s)",
        (SET, key_set, generation, seq, op, ref),
    )


def status(**columns: object) -> tuple[str, tuple[object, ...]]:
    values = {"set_id": SET, "node_id": "n-1", "key_set": "partners", "epoch": 1, "generation": 1, "result": "ack", **columns}
    return f"INSERT INTO node_credential_status ({', '.join(values)}) VALUES ({', '.join(['%s'] * len(values))})", tuple(values.values())


CHECK = psycopg.errors.CheckViolation
FOREIGN = psycopg.errors.ForeignKeyViolation
UNIQUE = psycopg.errors.UniqueViolation

REFUSED = [
    # key sets: lifetime, generation, kind and id grammar
    pytest.param(key_set(max_lifetime_days=0), CHECK, id="key-set-lifetime-0"),
    pytest.param(key_set(max_lifetime_days=1831), CHECK, id="key-set-lifetime-1831"),
    pytest.param(key_set(generation=0), CHECK, id="key-set-generation-0"),
    pytest.param(key_set(kind="jwt"), CHECK, id="key-set-kind"),
    pytest.param(key_set(id="Bad_Id"), CHECK, id="key-set-id"),
    pytest.param(key_set(set_id="00000000-0000-0000-0000-0000000000c3"), FOREIGN, id="key-set-unknown-deployment-set"),
    pytest.param(key_set(id="partners"), UNIQUE, id="key-set-duplicate"),
    # consumers
    pytest.param(consumer(roles=[f"r{i}" for i in range(9)]), CHECK, id="consumer-9-roles"),
    pytest.param(consumer(tenant="Bad_Tenant"), CHECK, id="consumer-tenant"),
    pytest.param(consumer(description="d" * 257), CHECK, id="consumer-description"),
    pytest.param(consumer(version=0), CHECK, id="consumer-version"),
    pytest.param(consumer(id="a" * 64), CHECK, id="consumer-id-64-characters"),
    pytest.param(consumer(key_set="other"), FOREIGN, id="consumer-key-set-of-another-set"),
    pytest.param(consumer(id="acme"), UNIQUE, id="consumer-duplicate"),
    # verifier keys
    pytest.param(verifier(version=0), CHECK, id="verifier-version-0"),
    pytest.param(verifier(ciphertext=b"\0" * 47), CHECK, id="verifier-ciphertext-47"),
    pytest.param(verifier(nonce=b"\0" * 11), CHECK, id="verifier-nonce-11"),
    pytest.param(verifier(wrapped=b"\0" * 49), CHECK, id="verifier-wrapped-key-49"),
    pytest.param(verifier(wrap_nonce=b"\0" * 13), CHECK, id="verifier-wrap-nonce-13"),
    pytest.param(verifier(kek="Bad_Kek"), CHECK, id="verifier-kek-id"),
    pytest.param(verifier(version=1), UNIQUE, id="verifier-duplicate-version"),
    pytest.param(verifier(key_set="other"), FOREIGN, id="verifier-key-set-of-another-set"),
    # credentials
    pytest.param(credential(mac=b"\x01" * 31), CHECK, id="credential-mac-31"),
    pytest.param(credential(lookup=b"\x07" * 9), CHECK, id="credential-lookup-9"),
    pytest.param(credential(lookup=b"\x07" * 11), CHECK, id="credential-lookup-11"),
    pytest.param(credential(consumer="nobody"), FOREIGN, id="credential-unknown-consumer"),
    pytest.param(credential(vk_version=2), FOREIGN, id="credential-unknown-verifier-key"),
    pytest.param(credential(key_set="second"), FOREIGN, id="credential-consumer-of-another-key-set"),
    pytest.param(credential(key_set="other"), FOREIGN, id="credential-key-set-of-another-set"),
    pytest.param(credential(set_id=OTHER_SET, key_set="other"), FOREIGN, id="credential-consumer-of-another-set"),
    pytest.param(credential(set_id=OTHER_SET, consumer="acme-b"), FOREIGN, id="credential-in-a-set-without-that-key-set"),
    pytest.param((CRED.format(extra=", revoked_at", values=", now()"), (SET, "partners", ID1, "acme", 1, MAC)), CHECK, id="credential-revoked-without-revoker"),
    pytest.param((CRED.format(extra=", revoked_by", values=", 'x'"), (SET, "partners", ID1, "acme", 1, MAC)), CHECK, id="credential-revoker-without-revocation"),
    pytest.param((CRED.format(extra=", replaced_by", values=", %s"), (SET, "partners", ID1, "acme", 1, MAC, b"\x02" * 9)), CHECK, id="credential-replaced-by-9"),
    pytest.param((CRED.format(extra=", description", values=", %s"), (SET, "partners", ID1, "acme", 1, MAC, "d" * 257)), CHECK, id="credential-description"),
    # the changelog
    pytest.param(change(op="rename"), CHECK, id="change-op"),
    pytest.param(change(ref=""), CHECK, id="change-ref-empty"),
    pytest.param(change(ref="r" * 129), CHECK, id="change-ref-129"),
    pytest.param(change(generation=1), CHECK, id="change-generation-1"),
    pytest.param(change(generation=0), CHECK, id="change-generation-0"),
    pytest.param(change(seq=-1), CHECK, id="change-seq-negative"),
    pytest.param(change(key_set="ghost"), FOREIGN, id="change-unknown-key-set"),
    # what the nodes reported
    pytest.param(status(result="maybe"), CHECK, id="status-result"),
    pytest.param(status(error_code="e" * 65), CHECK, id="status-error-code"),
    pytest.param(status(key_set="Bad_Set"), CHECK, id="status-key-set-grammar"),
]


@pytest.mark.parametrize(("statement", "error"), REFUSED)
def test_a_row_outside_the_table_rules_is_refused(conn: psycopg.Connection, statement: tuple[str, tuple[object, ...]], error: type[Exception]) -> None:
    conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('n-1', %s, 't', 't')", (SET,))
    conn.execute(*credential(lookup=ID1))  # a row to collide with
    conn.execute(*change())
    sql, params = statement
    with pytest.raises(error):
        conn.execute(sql, params)


def test_the_boundary_values_are_accepted(conn: psycopg.Connection) -> None:
    for statement in (
        key_set(id="short", max_lifetime_days=1),
        key_set(id="long", max_lifetime_days=1830, generation=7),
        consumer(id="a" * 63, scopes=["s"] * 8, roles=["r"] * 8),
        verifier(version=2),
        change(generation=2, seq=0),
        change(generation=2, seq=1, op="vk_add", ref="r" * 64),
    ):
        conn.execute(*statement)


def test_a_credential_in_another_set_is_scoped_to_that_set(conn: psycopg.Connection) -> None:
    conn.execute(*credential(set_id=OTHER_SET, key_set="other", consumer="acme-b"))
    conn.execute(*credential(lookup=ID1))
    assert conn.execute("SELECT count(*) FROM credentials WHERE set_id = %s", (OTHER_SET,)).fetchone() == (1,)
    # the same lookup id may exist in two sets; within one set it is unique
    conn.execute(*credential(set_id=OTHER_SET, key_set="other", consumer="acme-b", lookup=ID1))
    with pytest.raises(UNIQUE):
        conn.execute(*credential(lookup=ID1))


def test_the_changelog_is_append_only_for_updates(conn: psycopg.Connection) -> None:
    conn.execute(*change())
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("UPDATE credential_changes SET ref = 'other'")
    conn.execute("DELETE FROM credential_changes")  # the distributor prunes old rows


def test_the_credential_outbox_keeps_its_rows(conn: psycopg.Connection) -> None:
    conn.execute("INSERT INTO credential_outbox (set_id, key_set, generation) VALUES (%s, 'partners', 2)", (SET,))
    conn.execute("UPDATE credential_outbox SET delivered_at = now()")
    with pytest.raises(UNIQUE):
        conn.execute("INSERT INTO credential_outbox (set_id, key_set, generation) VALUES (%s, 'partners', 2)", (SET,))
    conn.execute("INSERT INTO credential_outbox (set_id, key_set, generation) VALUES (%s, 'second', 2)", (SET,))
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("DELETE FROM credential_outbox")
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("TRUNCATE credential_outbox")


@pytest.mark.parametrize("table", ["credentials", "verifier_keys", "key_sets", "consumers"])
def test_the_key_tables_cannot_be_truncated(conn: psycopg.Connection, table: str) -> None:
    conn.execute(*credential(lookup=ID1))
    with pytest.raises((psycopg.errors.RestrictViolation, psycopg.errors.FeatureNotSupported)):
        conn.execute(f"TRUNCATE {table}")
    row = conn.execute("SELECT count(*) FROM credentials").fetchone()
    assert row == (1,)
