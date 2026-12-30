"""The tables of the client certificate migration: a key set of either kind, what a row may still change, the cap that
counts revoked entries and unregistered revocations, and the changelog."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator

import psycopg
import pytest

SET = "00000000-0000-0000-0000-0000000000c1"
LIVE = "now() + interval '1 day'"
GONE = "now() - interval '1 day'"
VK = (b"\0" * 48, b"\0" * 12, b"\0" * 48, b"\0" * 12)
HASH = "ab" * 32


@pytest.fixture
def conn(database: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(database, autocommit=True) as connection:
        connection.execute("INSERT INTO deployment_sets (id, name) VALUES (%s, 'cert-schema-test')", (SET,))
        connection.execute("INSERT INTO key_sets (set_id, id, kind, created_by) VALUES (%s, 'partner-certs', 'client_cert', 'test')", (SET,))
        connection.execute("INSERT INTO key_sets (set_id, id, kind, created_by) VALUES (%s, 'partner-keys', 'api_key', 'test')", (SET,))
        connection.execute(
            """INSERT INTO verifier_keys (set_id, key_set, vk_version, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id)
               VALUES (%s, 'partner-keys', 1, %s, %s, %s, %s, 'kek-1')""",
            (SET, *VK),
        )
        for key_set, consumer in (("partner-certs", "orders"), ("partner-certs", "billing"), ("partner-keys", "acme")):
            connection.execute("INSERT INTO consumers (set_id, key_set, id, created_by) VALUES (%s, %s, %s, 'test')", (SET, key_set, consumer))
        yield connection


def entry_id(n: int) -> bytes:
    return n.to_bytes(10, "big")


def add(conn: psycopg.Connection, n: int, *, key_set: str = "partner-certs", consumer: str = "orders", expires: str = LIVE,
        kind: str = "san_dns", value: str | None = None) -> None:
    conn.execute(
        f"""INSERT INTO cert_credentials (set_id, key_set, id, consumer, match_kind, match_value, created_by, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, 'test', {expires})""",
        (SET, key_set, entry_id(n), consumer, kind, value if value is not None else f"host{n}.example.test"),
    )


def deny(conn: psycopg.Connection, value: str, *, kind: str = "cert_sha256", until: str = LIVE, key_set: str = "partner-certs") -> None:
    conn.execute(
        f"INSERT INTO cert_revocations (set_id, key_set, kind, value, until, created_by) VALUES (%s, %s, %s, %s, {until}, 'test')",
        (SET, key_set, kind, value),
    )


def fill(conn: psycopg.Connection, count: int, first: int = 1, expires: str = LIVE, consumers: int = 1000) -> None:
    """`count` entries with ids first, first + 1, ... spread over `consumers` consumers, in one statement."""
    conn.execute(
        f"""INSERT INTO consumers (set_id, key_set, id, created_by)
            SELECT %s, 'partner-certs', 'fill-' || g, 'test' FROM generate_series(1, %s) AS g ON CONFLICT DO NOTHING""",
        (SET, consumers),
    )
    conn.execute(
        f"""INSERT INTO cert_credentials (set_id, key_set, id, consumer, match_kind, match_value, created_by, expires_at)
            SELECT %s, 'partner-certs', substring(int8send(g::bigint) FROM 1 FOR 8) || '\\x0000'::bytea,
                   'fill-' || (1 + g %% %s), 'san_dns', 'h' || g || '.example.test', 'test', {expires}
            FROM generate_series(%s::bigint, %s::bigint) AS g""",
        (SET, consumers, first, first + count - 1),
    )


def count(conn: psycopg.Connection, sql: str) -> int:
    row = conn.execute(sql).fetchone()
    assert row is not None
    return int(row[0])


def test_a_client_cert_key_set_can_be_created(conn: psycopg.Connection) -> None:
    assert conn.execute("SELECT id, kind FROM key_sets ORDER BY id").fetchall() == [("partner-certs", "client_cert"), ("partner-keys", "api_key")]
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO key_sets (set_id, id, kind, created_by) VALUES (%s, 'odd', 'mtls', 'test')", (SET,))
    with pytest.raises(psycopg.errors.RestrictViolation, match="kind"):
        conn.execute("UPDATE key_sets SET kind = 'api_key' WHERE id = 'partner-certs'")
    add(conn, 1)
    add(conn, 2, kind="san_uri", value="spiffe://acme/orders")
    add(conn, 3, kind="spki_sha256", value=HASH)
    deny(conn, HASH)
    assert count(conn, "SELECT count(*) FROM cert_credentials") == 3 and count(conn, "SELECT count(*) FROM cert_revocations") == 1


def test_an_api_key_row_cannot_join_a_client_cert_set(conn: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.CheckViolation, match="kind"):
        conn.execute(
            """INSERT INTO credentials (set_id, key_set, lookup_id, consumer, vk_version, mac, created_by, expires_at)
               VALUES (%s, 'partner-certs', %s, 'orders', 1, %s, 'test', now() + interval '1 day')""",
            (SET, entry_id(1), b"\x01" * 32),
        )
    with pytest.raises(psycopg.errors.CheckViolation, match="kind"):
        conn.execute(
            """INSERT INTO verifier_keys (set_id, key_set, vk_version, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id)
               VALUES (%s, 'partner-certs', 1, %s, %s, %s, %s, 'kek-1')""",
            (SET, *VK),
        )
    conn.execute(
        """INSERT INTO credentials (set_id, key_set, lookup_id, consumer, vk_version, mac, created_by, expires_at)
           VALUES (%s, 'partner-keys', %s, 'acme', 1, %s, 'test', now() + interval '1 day')""",
        (SET, entry_id(1), b"\x01" * 32),
    )


def test_a_cert_credential_cannot_join_an_api_key_set(conn: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        add(conn, 1, key_set="partner-keys", consumer="acme")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        deny(conn, HASH, key_set="partner-keys")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        add(conn, 2, consumer="ghost")


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("san_dns", "*.example.test"), ("san_dns", "Host.example.test"), ("san_dns", "host.example.test."), ("san_dns", ""),
        ("san_dns", "-a.example.test"), ("san_dns", "a" * 64 + ".test"), ("san_dns", ("a." * 127) + "bc"),
        ("san_uri", "no-scheme"), ("san_uri", "spiffe:"), ("san_uri", "spiffe://a b"), ("san_uri", "1ab://x"),
        ("san_uri", "spiffe://" + "x" * 504),
        ("spki_sha256", "AB" * 32), ("spki_sha256", "ab" * 31), ("spki_sha256", "ab" * 32 + "\n"),
    ],
)
def test_a_match_value_outside_the_node_grammar_is_refused(conn: psycopg.Connection, kind: str, value: str) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        add(conn, 1, kind=kind, value=value)


@pytest.mark.parametrize(
    ("kind", "value"),
    [("san_dns", "a_b.example-1.test"), ("san_dns", "x"), ("san_uri", "spiffe://" + "x" * 503), ("san_uri", "urn:a:b"), ("spki_sha256", "0f" * 32)],
)
def test_a_match_value_inside_the_node_grammar_is_kept(conn: psycopg.Connection, kind: str, value: str) -> None:
    add(conn, 1, kind=kind, value=value)


def test_a_cert_credential_row_is_append_only_except_expiry_and_revocation(conn: psycopg.Connection) -> None:
    add(conn, 1)
    conn.execute("UPDATE cert_credentials SET expires_at = expires_at - interval '1 hour', replaced_by = %s", (entry_id(2),))
    with pytest.raises(psycopg.errors.RestrictViolation, match="shortened"):
        conn.execute("UPDATE cert_credentials SET expires_at = expires_at + interval '2 days'")
    for column, value in (("match_value", "other.example.test"), ("match_kind", "san_uri"), ("consumer", "billing"), ("created_by", "someone"), ("description", "x")):
        with pytest.raises(psycopg.errors.RestrictViolation, match="only expires_at"):
            conn.execute(f"UPDATE cert_credentials SET {column} = %s", (value,))
    conn.execute("UPDATE cert_credentials SET revoked_at = now(), revoked_by = 'tester'")
    with pytest.raises(psycopg.errors.RestrictViolation, match="final"):
        conn.execute("UPDATE cert_credentials SET revoked_at = NULL, revoked_by = NULL")
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("DELETE FROM cert_credentials")
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("TRUNCATE cert_credentials")


def test_a_revocation_row_can_only_last_longer(conn: psycopg.Connection) -> None:
    deny(conn, HASH, kind="spki_sha256")
    with pytest.raises(psycopg.errors.UniqueViolation):
        deny(conn, HASH, kind="spki_sha256")
    deny(conn, HASH, kind="cert_sha256")  # the same hash under the other kind is another revocation
    conn.execute("UPDATE cert_revocations SET until = until + interval '1 day'")
    with pytest.raises(psycopg.errors.RestrictViolation, match="longer"):
        conn.execute("UPDATE cert_revocations SET until = until - interval '2 days'")
    with pytest.raises(psycopg.errors.RestrictViolation, match="only until"):
        conn.execute("UPDATE cert_revocations SET value = %s", ("cd" * 32,))
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("DELETE FROM cert_revocations")
    with pytest.raises(psycopg.errors.CheckViolation):
        deny(conn, "AB" * 32)
    with pytest.raises(psycopg.errors.CheckViolation):
        deny(conn, "ab" * 31)
    with pytest.raises(psycopg.errors.CheckViolation):
        deny(conn, HASH, kind="san_dns")


def test_the_cap_of_ten_thousand_counts_tombstones(conn: psycopg.Connection) -> None:
    fill(conn, 9_997)
    conn.execute("UPDATE cert_credentials SET revoked_at = now(), revoked_by = 'tester' WHERE id = %s", ((1).to_bytes(8, "big") + b"\0\0",))
    # A revoked entry keeps its slot until its expiry, and so does a revocation of a hash nobody registered.
    deny(conn, "01" * 32)
    deny(conn, "02" * 32, kind="spki_sha256")
    add(conn, 20_000)
    assert count(conn, "SELECT (SELECT count(*) FROM cert_credentials) + (SELECT count(*) FROM cert_revocations)") == 10_000
    with pytest.raises(psycopg.errors.CheckViolation, match="credential_set_full"):
        add(conn, 20_001)
    with pytest.raises(psycopg.errors.CheckViolation, match="credential_set_full"):
        deny(conn, "03" * 32)


def test_expired_rows_do_not_count_toward_the_cap(conn: psycopg.Connection) -> None:
    fill(conn, 9_990)
    fill(conn, 5, first=100_000, expires=GONE)
    for n in range(5):
        deny(conn, f"{n:02x}" * 32, until=GONE)
    for n in range(9):
        add(conn, 30_000 + n)
    add(conn, 30_100)
    with pytest.raises(psycopg.errors.CheckViolation, match="credential_set_full"):
        add(conn, 30_101)


def test_the_cap_counts_one_key_set_at_a_time(conn: psycopg.Connection) -> None:
    conn.execute("INSERT INTO key_sets (set_id, id, kind, created_by) VALUES (%s, 'second-certs', 'client_cert', 'test')", (SET,))
    conn.execute("INSERT INTO consumers (set_id, key_set, id, created_by) VALUES (%s, 'second-certs', 'orders', 'test')", (SET,))
    fill(conn, 10_000)
    add(conn, 40_000, key_set="second-certs")


def test_a_consumer_holds_at_most_ten_active_entries(conn: psycopg.Connection) -> None:
    for n in range(1, 11):
        add(conn, n)
    with pytest.raises(psycopg.errors.CheckViolation, match="credential_limit"):
        add(conn, 11)
    add(conn, 12, consumer="billing")  # another consumer has its own ten
    conn.execute("UPDATE cert_credentials SET revoked_at = now(), revoked_by = 'tester' WHERE id = %s", (entry_id(1),))
    add(conn, 13)  # a revoked entry no longer counts as active, though it keeps its slot under the set cap
    conn.execute("UPDATE cert_credentials SET expires_at = now() - interval '1 second' WHERE id = %s", (entry_id(2),))
    add(conn, 14)


def test_the_changelog_accepts_the_new_ops(conn: psycopg.Connection) -> None:
    for seq, op in enumerate(("upsert_cert_credential", "remove_cert_credential", "cert_revoke")):
        conn.execute("INSERT INTO credential_changes (set_id, key_set, generation, seq, op, ref) VALUES (%s, 'partner-certs', 2, %s, %s, 'AAAAAAAAAAAAAAAA')", (SET, seq, op))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO credential_changes (set_id, key_set, generation, seq, op, ref) VALUES (%s, 'partner-certs', 2, 9, 'cert_nonsense', 'x')", (SET,))
    conn.execute("INSERT INTO credential_changes (set_id, key_set, generation, seq, op, ref) VALUES (%s, 'partner-keys', 2, 0, 'upsert_credential', 'AAAAAAAAAAAAAAAA')", (SET,))


def test_a_changelog_ref_can_name_a_fingerprint(conn: psycopg.Connection) -> None:
    insert = "INSERT INTO credential_changes (set_id, key_set, generation, seq, op, ref) VALUES (%s, 'partner-certs', 3, %s, 'cert_revoke', %s)"
    conn.execute(insert, (SET, 0, "cert:" + HASH))  # 69 characters
    conn.execute(insert, (SET, 1, "spki:" + HASH))  # 70
    conn.execute(insert, (SET, 2, "x" * 128))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(insert, (SET, 3, "x" * 129))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(insert, (SET, 4, ""))


def test_a_lapsed_revocation_cannot_be_revived_past_the_cap(conn: psycopg.Connection) -> None:
    fill(conn, 9_999)
    deny(conn, "01" * 32, until=GONE)  # lapsed: not counted
    add(conn, 50_000)  # 10,000 live now
    with pytest.raises(psycopg.errors.CheckViolation, match="credential_set_full"):
        conn.execute("UPDATE cert_revocations SET until = now() + interval '1 day'")
    assert count(conn, "SELECT count(*) FROM cert_revocations WHERE until > now()") == 0


def test_a_revocation_can_be_extended_below_the_cap(conn: psycopg.Connection) -> None:
    fill(conn, 9_990)
    deny(conn, "01" * 32, until=GONE)
    conn.execute("UPDATE cert_revocations SET until = now() + interval '1 day'")  # revived: 9,991 live
    conn.execute("UPDATE cert_revocations SET until = now() + interval '5 days'")  # live to live: no new slot
    deny(conn, "02" * 32)
    assert count(conn, "SELECT (SELECT count(*) FROM cert_credentials) + (SELECT count(*) FROM cert_revocations WHERE until > now())") == 9_992


def test_a_live_revocation_extended_at_the_cap_keeps_its_slot(conn: psycopg.Connection) -> None:
    fill(conn, 9_999)
    deny(conn, "01" * 32)  # 10,000 live
    conn.execute("UPDATE cert_revocations SET until = until + interval '1 day'")


def test_no_other_update_can_bring_an_entry_back(conn: psycopg.Connection) -> None:
    """An entry's expiry can only be shortened and a revocation is final, so a lapsed entry never counts again."""
    add(conn, 1, expires=GONE)
    with pytest.raises(psycopg.errors.RestrictViolation, match="shortened"):
        conn.execute("UPDATE cert_credentials SET expires_at = now() + interval '1 day'")
    conn.execute("UPDATE cert_credentials SET revoked_at = now(), revoked_by = 'tester'")
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("UPDATE cert_credentials SET expires_at = now() + interval '1 day'")


@pytest.mark.parametrize("order", ["revocation-first", "entry-first"])
def test_a_revocation_and_an_entry_at_the_cap_cannot_both_pass(conn: psycopg.Connection, database: str, order: str) -> None:
    fill(conn, 9_999)
    outcomes: list[str] = []

    def first_op(c: psycopg.Connection) -> None:
        if order == "revocation-first":
            deny(c, "01" * 32)
        else:
            add(c, 60_000)

    def second_insert() -> None:
        with psycopg.connect(database, autocommit=True) as other:
            try:
                if order == "revocation-first":
                    add(other, 60_001)
                else:
                    deny(other, "02" * 32)
                outcomes.append("inserted")
            except psycopg.errors.CheckViolation:
                outcomes.append("full")

    with psycopg.connect(database) as first:
        first_op(first)  # not committed yet: holds the key set row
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
    assert count(conn, "SELECT (SELECT count(*) FROM cert_credentials) + (SELECT count(*) FROM cert_revocations)") == 10_000
