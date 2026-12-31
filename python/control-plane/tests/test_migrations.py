from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from pathlib import Path

import psycopg
import pytest
from conftest import PgServer

from gateway_control.store.migrate import Migration, MigrationError, load_migrations, migrate, pending

TABLES = {"deployment_sets", "drafts", "validations", "revisions", "audit_log", "outbox", "role_assignments", "schema_migrations",
          "set_epochs", "node_identities", "node_status", "set_policies", "rollouts",
          "secrets", "secret_versions", "revision_secrets",
          "key_sets", "verifier_keys", "consumers", "credentials", "credential_changes", "node_credential_status",
          "cert_credentials", "cert_revocations"}
SHIPPED = [m.version for m in load_migrations()]  # [1, 2, 3, 4, 5, 6, 7]
NEXT = SHIPPED[-1] + 1  # a version after every shipped migration, for test-only migrations


def connect(dsn: str) -> psycopg.Connection:
    return psycopg.connect(dsn, autocommit=True)


def test_the_package_ships_its_migrations_in_order() -> None:
    migrations = load_migrations()
    assert [(m.version, m.name) for m in migrations] == [
        (1, "initial"), (2, "distribution"), (3, "rollout"), (4, "secrets"), (5, "credentials"), (6, "drop_credential_outbox"),
        (7, "client_cert_credentials"),
    ]
    assert all(len(m.sha256) == 64 for m in migrations)


def test_fresh_apply_then_rerun_is_a_no_op(empty_database: str) -> None:
    with connect(empty_database) as conn:
        assert [m.version for m in pending(conn, load_migrations())] == SHIPPED
        assert migrate(conn, load_migrations()) == SHIPPED
        assert migrate(conn, load_migrations()) == []
        assert pending(conn, load_migrations()) == []
        tables = {r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
        recorded = conn.execute("SELECT version, name, sha256 FROM schema_migrations").fetchall()
    assert tables == TABLES
    assert recorded == [(m.version, m.name, m.sha256) for m in load_migrations()]


def test_the_credential_outbox_does_not_exist_once_migrated(empty_database: str) -> None:
    with connect(empty_database) as conn:
        migrate(conn, load_migrations())
        assert conn.execute("SELECT to_regclass('credential_outbox'), to_regclass('credential_outbox_undelivered')").fetchone() == (None, None)


def test_a_database_that_holds_outbox_rows_loses_the_table_without_error(empty_database: str) -> None:
    through_five = [m for m in load_migrations() if m.version <= 5]
    with connect(empty_database) as conn:
        migrate(conn, through_five)
        set_id = conn.execute("INSERT INTO deployment_sets (name) VALUES ('old') RETURNING id").fetchone()[0]  # type: ignore[index]
        conn.execute("INSERT INTO key_sets (set_id, id, kind, created_by) VALUES (%s, 'partners', 'api_key', 't')", (set_id,))
        conn.execute("INSERT INTO credential_outbox (set_id, key_set, generation) VALUES (%s, 'partners', 1)", (set_id,))
        assert migrate(conn, load_migrations()) == [6, 7]
        assert conn.execute("SELECT to_regclass('credential_outbox')").fetchone() == (None,)
        assert conn.execute("SELECT count(*) FROM key_sets").fetchone() == (1,)


def test_a_changed_migration_is_refused(empty_database: str) -> None:
    original = load_migrations()
    tampered = [Migration(1, "initial", original[0].sql + "\n-- edited\n", hashlib.sha256(b"edited").hexdigest())]
    with connect(empty_database) as conn:
        migrate(conn, original)
        with pytest.raises(MigrationError) as error:
            migrate(conn, tampered)
        assert error.value.code == "migration_checksum_mismatch"
        with pytest.raises(MigrationError):
            pending(conn, tampered)


def test_a_failing_migration_rolls_back_alone(empty_database: str) -> None:
    broken = [*load_migrations(), Migration(NEXT, "broken", "CREATE TABLE later (id int); SELECT 1/0;", "0" * 64)]
    with connect(empty_database) as conn:
        with pytest.raises(psycopg.errors.DivisionByZero):
            migrate(conn, broken)
        assert [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")] == SHIPPED
        assert conn.execute("SELECT to_regclass('later')").fetchone() == (None,)


def test_concurrent_runners_serialise(empty_database: str) -> None:
    results: list[list[int]] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def runner() -> None:
        try:
            with connect(empty_database) as conn:
                barrier.wait()
                results.append(migrate(conn, load_migrations()))
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    threads = [threading.Thread(target=runner) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert errors == []
    assert sorted(results) == [[], SHIPPED]


def test_migrate_needs_an_autocommit_connection(empty_database: str) -> None:
    with psycopg.connect(empty_database) as conn:  # autocommit off
        with pytest.raises(ValueError, match="autocommit"):
            migrate(conn, load_migrations())
        assert conn.execute("SELECT to_regclass('schema_migrations')").fetchone() == (None,)  # nothing ran, no lock taken


class _UnlockFails:
    """A connection whose advisory unlock fails, as when the connection dropped mid-migration."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn
        self.autocommit = conn.autocommit

    def execute(self, query: object, *args: object, **kwargs: object) -> psycopg.Cursor:
        if isinstance(query, str) and "pg_advisory_unlock" in query:
            raise psycopg.OperationalError("the connection is lost")
        return self._conn.execute(query, *args, **kwargs)  # type: ignore[arg-type]

    def __getattr__(self, name: str) -> object:
        return getattr(self._conn, name)


def test_a_failed_unlock_never_hides_the_original_error(empty_database: str) -> None:
    broken = [*load_migrations(), Migration(NEXT, "broken", "SELECT 1/0;", "0" * 64)]
    with connect(empty_database) as conn:
        with pytest.raises(psycopg.errors.DivisionByZero):
            migrate(_UnlockFails(conn), broken)  # type: ignore[arg-type]


def test_a_failed_unlock_after_success_is_not_an_error(empty_database: str) -> None:
    with connect(empty_database) as conn:
        assert migrate(_UnlockFails(conn), load_migrations()) == SHIPPED  # type: ignore[arg-type]


def test_a_dropped_connection_raises_the_connection_error(empty_database: str) -> None:
    drop = Migration(NEXT, "drop", "SELECT pg_terminate_backend(pg_backend_pid());", "0" * 64)
    with connect(empty_database) as conn:
        with pytest.raises(psycopg.OperationalError):
            migrate(conn, [*load_migrations(), drop])


def test_the_lock_is_released_after_a_failure(empty_database: str) -> None:
    broken = [*load_migrations(), Migration(NEXT, "broken", "SELECT 1/0;", "0" * 64)]
    with connect(empty_database) as first, connect(empty_database) as second:
        with pytest.raises(psycopg.errors.DivisionByZero):
            migrate(first, broken)
        assert second.execute("SELECT pg_try_advisory_lock(7302021401)").fetchone() == (True,)


def test_load_migrations_reads_a_directory(tmp_path: Path) -> None:
    (tmp_path / "0002_second.sql").write_text("SELECT 2;")
    (tmp_path / "0001_first.sql").write_text("SELECT 1;")
    (tmp_path / "notes.txt").write_text("ignored")
    assert [m.name for m in load_migrations(tmp_path)] == ["first", "second"]


# --- triggers ------------------------------------------------------------------------------------


def _set(conn: psycopg.Connection) -> uuid.UUID:
    row = conn.execute("INSERT INTO deployment_sets (name) VALUES (%s) RETURNING id", (f"s-{uuid.uuid4().hex[:8]}",)).fetchone()
    assert row is not None
    conn.execute("INSERT INTO drafts (set_id) VALUES (%s)", (row[0],))
    return row[0]


def _revision(conn: psycopg.Connection, set_id: uuid.UUID, generation: int, document: bytes | None = None, sha: bytes | None = None) -> None:
    document = document if document is not None else b'{"generation":%d}' % generation
    conn.execute(
        """INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version)
           VALUES (%s, %s, %s, %s, 'test', 1)""",
        (set_id, generation, sha if sha is not None else hashlib.sha256(document).digest(), document),
    )


def test_generations_must_be_gapless(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        for wrong in (0, 2):
            with pytest.raises(psycopg.errors.CheckViolation):
                _revision(conn, set_id, wrong)
        _revision(conn, set_id, 1)
        with pytest.raises(psycopg.errors.CheckViolation):
            _revision(conn, set_id, 3)
        with pytest.raises(psycopg.errors.CheckViolation):
            _revision(conn, set_id, 1)
        _revision(conn, set_id, 2)
        other = _set(conn)
        _revision(conn, other, 1)  # generations are per set
        assert conn.execute("SELECT generation FROM revisions WHERE set_id = %s ORDER BY 1", (set_id,)).fetchall() == [(1,), (2,)]


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE revisions SET published_by = 'mallory'",
        "DELETE FROM revisions",
        "TRUNCATE revisions CASCADE",
        "UPDATE audit_log SET actor = 'mallory'",
        "DELETE FROM audit_log",
        "TRUNCATE audit_log",
    ],
)
def test_revisions_and_audit_are_append_only(database: str, statement: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        _revision(conn, set_id, 1)
        conn.execute(
            "INSERT INTO audit_log (actor, action, result, request_id) VALUES ('a', 'draft.update', 'ok', %s)",
            (uuid.uuid4(),),
        )
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute(statement)
        assert conn.execute("SELECT count(*) FROM revisions").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM audit_log").fetchone() == (1,)


def test_one_global_and_one_set_override_per_subject(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        insert = "INSERT INTO role_assignments (subject, set_id, role, granted_by) VALUES ('bob', %s, 'editor', 'root')"
        conn.execute(insert, (None,))
        conn.execute(insert, (set_id,))
        for scope in (None, set_id):
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(insert, (scope,))


# --- hardening that cannot be added after release -------------------------------------------


def test_a_set_cannot_be_renamed_or_re_keyed(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        name = conn.execute("SELECT name FROM deployment_sets WHERE id = %s", (set_id,)).fetchone()
        assert name is not None
        with pytest.raises(psycopg.errors.RestrictViolation, match="immutable"):
            conn.execute("UPDATE deployment_sets SET name = 'renamed' WHERE id = %s", (set_id,))
        with pytest.raises(psycopg.errors.RestrictViolation, match="immutable"):
            conn.execute("UPDATE deployment_sets SET id = gen_random_uuid() WHERE id = %s", (set_id,))
        conn.execute("UPDATE deployment_sets SET name = name WHERE id = %s", (set_id,))  # a no-op is not a rename
        conn.execute("UPDATE deployment_sets SET created_at = now() WHERE id = %s", (set_id,))
        assert conn.execute("SELECT name FROM deployment_sets WHERE id = %s", (set_id,)).fetchone() == name


def test_a_revision_sha_must_be_the_sha256_of_its_document(database: str) -> None:
    document = b'{"routes":[]}'
    with connect(database) as conn:
        set_id = _set(conn)
        for wrong in (hashlib.sha256(b"other").digest(), b"\x00" * 32):
            with pytest.raises(psycopg.errors.CheckViolation):
                _revision(conn, set_id, 1, document, wrong)
        _revision(conn, set_id, 1, document)
        stored = conn.execute("SELECT content_sha256 = sha256(document) FROM revisions WHERE set_id = %s", (set_id,)).fetchone()
        assert stored == (True,)


# --- the test cluster -----------------------------------------------------------------------


def test_the_cluster_the_tests_start_has_no_tcp_listener(pg: PgServer) -> None:
    """With GATEWAY_CONTROL_TEST_DSN (CI) the server is the postgres:17 service, not ours to judge."""
    if not pg.started_here:
        assert os.environ.get("GATEWAY_CONTROL_TEST_DSN")
        return
    with pg.admin() as conn:
        assert conn.execute("SHOW listen_addresses").fetchone() == ("",)
        assert conn.execute("SELECT inet_server_addr()").fetchone() == (None,)  # we are on the Unix socket
        socket_dir = conn.execute("SHOW unix_socket_directories").fetchone()
    assert socket_dir is not None and oct(os.stat(socket_dir[0]).st_mode & 0o777) == "0o700"
    assert pg.admin_dsn.startswith("host=/")


# --- constraints on validations and the outbox ---------------------------------------------------


def test_a_validation_is_per_set_sha_and_gatewayd_version(database: str) -> None:
    sha = hashlib.sha256(b"doc").digest()
    insert = "INSERT INTO validations (set_id, content_sha256, gatewayd_version, valid, errors) VALUES (%s, %s, %s, true, '[]')"
    with connect(database) as conn:
        set_id = _set(conn)
        conn.execute(insert, (set_id, sha, "gatewayd 0.1.0"))
        conn.execute(insert, (set_id, sha, "gatewayd 0.2.0"))  # same document, another gatewayd: its own row
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(insert, (set_id, sha, "gatewayd 0.1.0"))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(insert, (set_id, sha, ""))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(insert, (set_id, b"short", "gatewayd 0.3.0"))
        too_many = "INSERT INTO validations (set_id, content_sha256, gatewayd_version, valid, errors) VALUES (%s, %s, 'v', false, %s::jsonb)"
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(too_many, (set_id, sha, json.dumps([{"code": "x"}] * 201)))
        conn.execute(too_many, (set_id, hashlib.sha256(b"other").digest(), json.dumps([{"code": "x"}] * 200)))


def test_the_outbox_follows_revisions(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        insert = "INSERT INTO outbox (set_id, generation) VALUES (%s, %s)"
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            conn.execute(insert, (set_id, 1))  # no such revision
        _revision(conn, set_id, 1)
        conn.execute(insert, (set_id, 1))
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(insert, (set_id, 1))
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            conn.execute(insert, (uuid.uuid4(), 1))


def test_outbox_rows_are_never_deleted(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        _revision(conn, set_id, 1)
        conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, 1)", (set_id,))
        with pytest.raises(psycopg.errors.RestrictViolation, match="outbox rows are never deleted"):
            conn.execute("DELETE FROM outbox")
        with pytest.raises(psycopg.errors.RestrictViolation, match="outbox rows are never deleted"):
            conn.execute("TRUNCATE outbox")
        conn.execute("UPDATE outbox SET delivered_at = now()")  # marking delivered is still allowed
        assert conn.execute("SELECT count(*) FROM outbox WHERE delivered_at IS NOT NULL").fetchone() == (1,)


# --- C2: 0002_distribution -----------------------------------------------------------------------


def test_0002_backfills_an_epoch_for_every_existing_set(empty_database: str) -> None:
    initial, distribution = load_migrations()[:2]
    with connect(empty_database) as conn:
        migrate(conn, [initial])
        conn.execute("INSERT INTO deployment_sets (name) VALUES ('payments')")
        assert migrate(conn, [initial, distribution]) == [2]
        assert conn.execute("SELECT s.name, e.epoch FROM set_epochs e JOIN deployment_sets s ON s.id = e.set_id").fetchall() == [("payments", 1)]


def test_a_new_set_gets_epoch_1_and_epochs_only_increase(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        assert conn.execute("SELECT epoch FROM set_epochs WHERE set_id = %s", (set_id,)).fetchone() == (1,)
        conn.execute("UPDATE set_epochs SET epoch = 3 WHERE set_id = %s", (set_id,))
        for statement in ("UPDATE set_epochs SET epoch = 3 WHERE set_id = %s", "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s"):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(statement, (set_id,))
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute("DELETE FROM set_epochs WHERE set_id = %s", (set_id,))
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute("TRUNCATE set_epochs")
        assert conn.execute("SELECT epoch FROM set_epochs WHERE set_id = %s", (set_id,)).fetchone() == (3,)


def test_node_identities_keep_their_set_and_notify_the_registry(database: str) -> None:
    with connect(database) as conn, connect(database) as listener:
        listener.execute("LISTEN gateway_control_registry")
        set_id, other = _set(conn), _set(conn)
        conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('edge-1', %s, 'a', 'a')", (set_id,))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE node_identities SET set_id = %s WHERE node_id = 'edge-1'", (other,))
        for bad in ("Edge-1", "-x", "x" * 64, "edge-1\n", "", "a_b", "ünï"):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES (%s, %s, 'a', 'a')", (bad, set_id))
        conn.execute("INSERT INTO node_status (node_id, connected) VALUES ('edge-1', true)")
        conn.execute("DELETE FROM node_identities WHERE node_id = 'edge-1'")
        assert conn.execute("SELECT count(*) FROM node_status").fetchone() == (0,)
        payloads = [n.payload for n in listener.notifies(timeout=2, stop_after=2)]
    assert payloads == ["edge-1", "edge-1"]


def test_node_identity_ids_at_the_pattern_edges_and_a_node_id_never_changes(database: str) -> None:
    insert = "INSERT INTO node_identities (node_id, set_id, description, created_by, updated_by) VALUES (%s, %s, %s, 'a', 'a')"
    with connect(database) as conn:
        set_id = _set(conn)
        for good in ("0", "a", "9-a", "x" * 63):
            conn.execute(insert, (good, set_id, None))
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(insert, ("a", set_id, None))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE node_identities SET node_id = 'b' WHERE node_id = 'a'")  # re-keying is as forbidden as moving
        conn.execute(insert, ("with-text", set_id, "d" * 256))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(insert, ("too-long", set_id, "d" * 257))
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            conn.execute(insert, ("orphan", uuid.uuid4(), None))
        conn.execute("UPDATE node_identities SET description = 'renamed', updated_by = 'b' WHERE node_id = 'a'")  # other columns stay editable


def test_node_status_defaults_and_constraints(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('edge-1', %s, 'a', 'a')", (set_id,))
        conn.execute("INSERT INTO node_status (node_id) VALUES ('edge-1')")
        assert conn.execute(
            "SELECT connected, capabilities, payload_formats, last_errors, compatibility, missing_capabilities FROM node_status"
        ).fetchone() == (False, [], [], [], "unknown", [])
        for statement in (
            "UPDATE node_status SET last_result = 'maybe'",
            "UPDATE node_status SET compatibility = 'partial'",
            "UPDATE node_status SET last_errors = '{}'::jsonb",
            "UPDATE node_status SET last_errors = (SELECT jsonb_agg(i) FROM generate_series(1, 201) i)",
            "INSERT INTO node_status (node_id) VALUES ('missing')",
        ):
            with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.ForeignKeyViolation)):
                conn.execute(statement)
        conn.execute("UPDATE node_status SET last_result = 'nack', compatibility = 'incompatible', last_errors = (SELECT jsonb_agg(i) FROM generate_series(1, 200) i)")


# --- C3: 0003_rollout ----------------------------------------------------------------------------


def _rollout(conn: psycopg.Connection, set_id: uuid.UUID, target: int, *, mode: str = "immediate", state: str = "promoted",
             cohort: list[str] | None = None, baseline: int | None = None) -> uuid.UUID:
    row = conn.execute(
        """INSERT INTO rollouts (set_id, target_generation, baseline_generation, mode, state, cohort, soak_seconds, created_by)
           VALUES (%s, %s, %s, %s, %s, %s, 300, 'test') RETURNING id""",
        (set_id, target, baseline, mode, state, cohort or []),
    ).fetchone()
    assert row is not None
    return row[0]


def test_0003_backfills_policies_and_one_promoted_rollout_per_published_set(empty_database: str) -> None:
    initial, distribution, rollout = load_migrations()[:3]
    with connect(empty_database) as conn:
        migrate(conn, [initial, distribution])
        published, empty = _set(conn), _set(conn)
        for generation in (1, 2, 3):
            _revision(conn, published, generation)
        conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('edge-1', %s, 'a', 'a')", (published,))
        assert migrate(conn, [initial, distribution, rollout]) == [3]
        policies = conn.execute("SELECT set_id, canary_soak_seconds, max_stale_seconds, version, updated_by FROM set_policies ORDER BY set_id").fetchall()
        assert sorted(policies) == sorted([(published, 300, None, 0, None), (empty, 300, None, 0, None)])
        assert conn.execute(
            """SELECT target_generation, baseline_generation, mode, state, cohort, soak_seconds, version, created_by, promoted_by,
                      promoted_at IS NOT NULL, ended_at IS NOT NULL, gate_since, halt_reason FROM rollouts WHERE set_id = %s""",
            (published,),
        ).fetchall() == [(3, None, "immediate", "promoted", [], 300, 1, "system:migration", "system:migration", True, True, None, None)]
        assert conn.execute("SELECT count(*) FROM rollouts WHERE set_id = %s", (empty,)).fetchone() == (0,)
        assert conn.execute("SELECT DISTINCT kind, rollback_of, max_stale_seconds FROM revisions").fetchall() == [("publish", None, None)]
        assert conn.execute("SELECT canary FROM node_identities").fetchall() == [(False,)]


def test_a_new_set_gets_its_policy_and_policies_are_bounded_and_never_deleted(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        assert conn.execute("SELECT canary_soak_seconds, max_stale_seconds, version FROM set_policies WHERE set_id = %s", (set_id,)).fetchone() == (300, None, 0)
        update = "UPDATE set_policies SET canary_soak_seconds = %s, max_stale_seconds = %s WHERE set_id = %s"
        for soak, limit in ((0, 1800), (86400, 31536000), (5, None)):
            conn.execute(update, (soak, limit, set_id))
        for soak, limit in ((-1, None), (86401, None), (0, 1799), (0, 31536001), (0, 0)):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(update, (soak, limit, set_id))
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute("DELETE FROM set_policies WHERE set_id = %s", (set_id,))
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute("TRUNCATE set_policies")


def test_revision_kind_rollback_of_and_limit_rules(database: str) -> None:
    insert = """INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version, kind, rollback_of, max_stale_seconds)
                VALUES (%s, %s, sha256(%s::bytea), %s::bytea, 'test', 1, %s, %s, %s)"""
    with connect(database) as conn:
        set_id = _set(conn)
        conn.execute(insert, (set_id, 1, b"a", b"a", "publish", None, 1800))
        for kind, rollback_of, limit in (("rollback", None, None), ("publish", 1, None), ("rollback", 2, None), ("other", None, None), ("publish", None, 1799)):
            with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.ForeignKeyViolation)):
                conn.execute(insert, (set_id, 2, b"b", b"b", kind, rollback_of, limit))
        conn.execute(insert, (set_id, 2, b"a", b"a", "rollback", 1, None))
        assert conn.execute("SELECT generation, kind, rollback_of, max_stale_seconds FROM revisions ORDER BY 1").fetchall() == [
            (1, "publish", None, 1800), (2, "rollback", 1, None),
        ]
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute("UPDATE revisions SET max_stale_seconds = NULL")  # still append-only


def test_rollouts_follow_their_revisions_and_one_is_open_per_set(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            _rollout(conn, set_id, 1)  # no such revision
        for generation in (1, 2, 3, 4):
            _revision(conn, set_id, generation)
        _rollout(conn, set_id, 1)
        with pytest.raises(psycopg.errors.UniqueViolation):
            _rollout(conn, set_id, 1)  # one rollout per revision
        for kwargs in (
            {"mode": "canary", "state": "canary", "cohort": []},  # a canary needs a cohort
            {"mode": "immediate", "state": "promoted", "cohort": ["edge-1"]},  # an immediate one has none
            {"mode": "immediate", "state": "canary"},  # immediate is promoted at creation
            {"mode": "canary", "state": "halted", "cohort": ["edge-1"]},  # a canary starts in canary
            {"mode": "canary", "state": "canary", "cohort": ["edge-1"], "baseline": 2},  # the baseline is older
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                _rollout(conn, set_id, 2, **kwargs)  # type: ignore[arg-type]
        _rollout(conn, set_id, 2, mode="canary", state="canary", cohort=["edge-1"], baseline=1)
        with pytest.raises(psycopg.errors.UniqueViolation):
            _rollout(conn, set_id, 3, mode="canary", state="canary", cohort=["edge-1"], baseline=1)  # one open per set
        _rollout(conn, set_id, 3)  # a promoted one beside the open one


@pytest.mark.parametrize(
    ("path", "legal"),
    [
        (["blocked", "canary", "halted", "promoted"], True),
        (["blocked", "halted", "superseded"], True),
        (["superseded"], True),
        (["blocked", "promoted"], True),
        (["halted", "canary"], False),
        (["promoted", "superseded"], False),
        (["superseded", "canary"], False),
    ],
)
def test_rollout_transitions_follow_the_state_machine(database: str, path: list[str], legal: bool) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        for generation in (1, 2):
            _revision(conn, set_id, generation)
        rollout_id = _rollout(conn, set_id, 2, mode="canary", state="canary", cohort=["edge-1"], baseline=1)
        *legal_steps, last = path
        for state in legal_steps:
            conn.execute("UPDATE rollouts SET state = %s, version = version + 1 WHERE id = %s", (state, rollout_id))
        step = "UPDATE rollouts SET state = %s, version = version + 1 WHERE id = %s"
        if legal:
            conn.execute(step, (last, rollout_id))
            assert conn.execute("SELECT state, version FROM rollouts WHERE id = %s", (rollout_id,)).fetchone() == (last, len(path) + 1)
        else:
            with pytest.raises(psycopg.errors.CheckViolation, match="illegal rollout transition"):
                conn.execute(step, (last, rollout_id))


def test_rollout_versions_identity_and_deletes(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        for generation in (1, 2):
            _revision(conn, set_id, generation)
        rollout_id = _rollout(conn, set_id, 2, mode="canary", state="canary", cohort=["edge-1"], baseline=1)
        conn.execute("UPDATE rollouts SET gate_since = now() WHERE id = %s", (rollout_id,))  # no state change: same version
        for statement in (
            "UPDATE rollouts SET gate_since = NULL, version = 2 WHERE id = %s",  # the ETag moves only with the state
            "UPDATE rollouts SET state = 'halted' WHERE id = %s",  # a state change moves it by one
            "UPDATE rollouts SET state = 'halted', version = 3 WHERE id = %s",
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(statement, (rollout_id,))
        for statement in (
            "UPDATE rollouts SET cohort = '{edge-2}' WHERE id = %s",
            "UPDATE rollouts SET soak_seconds = 1 WHERE id = %s",
            "UPDATE rollouts SET target_generation = 1 WHERE id = %s",
            "UPDATE rollouts SET created_by = 'mallory' WHERE id = %s",
            "DELETE FROM rollouts WHERE id = %s",
        ):
            with pytest.raises(psycopg.errors.RestrictViolation):
                conn.execute(statement, (rollout_id,))
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute("TRUNCATE rollouts")
        halt = """UPDATE rollouts SET state = 'halted', version = 2, halted_by = 'root', halt_reason = %s::jsonb WHERE id = %s"""
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(halt, (json.dumps([{"node_id": "edge-1", "code": "X", "pointer": ""}] * 201), rollout_id))
        conn.execute(halt, (json.dumps([{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}]), rollout_id))
        assert conn.execute("SELECT state, version FROM rollouts WHERE id = %s", (rollout_id,)).fetchone() == ("halted", 2)


def test_node_identities_gain_a_canary_flag(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('edge-1', %s, 'a', 'a')", (set_id,))
        conn.execute("INSERT INTO node_identities (node_id, set_id, canary, created_by, updated_by) VALUES ('edge-c', %s, true, 'a', 'a')", (set_id,))
        assert conn.execute("SELECT node_id, canary FROM node_identities ORDER BY 1").fetchall() == [("edge-1", False), ("edge-c", True)]
        conn.execute("UPDATE node_identities SET canary = true WHERE node_id = 'edge-1'")
        with pytest.raises(psycopg.errors.NotNullViolation):
            conn.execute("UPDATE node_identities SET canary = NULL WHERE node_id = 'edge-1'")
