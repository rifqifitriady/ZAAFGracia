"""Key rotation (E2 spec 9.8): `gateway-control rewrap-secrets` moves stored versions to the active key."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import psycopg
import pytest
from conftest import FakeIssuer, execute, insert_set, rows, seed_secret, write_config

from gateway_control import cli
from gateway_control.secret_keys import FileKeyWrap, Sealed, value_aad
from gateway_control.secret_rewrap import rewrap_all

OLD, NEW = bytes(range(32)), bytes(range(32, 64))


def config(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, *, active: str = "kek-new", old_bytes: bytes = OLD
) -> str:
    old, new = tmp_path / "old.key", tmp_path / "new.key"
    for path, data in ((old, old_bytes), (new, NEW)):
        path.write_bytes(data)
        path.chmod(0o600)
    section = {"keks": {"kek-test": str(old), "kek-new": str(new)}, "active": active}
    return str(write_config(tmp_path, dsn=database, issuer=issuer, gatewayd=gatewayd_bin, secrets=section))


@pytest.fixture
def stored(database: str) -> str:
    set_id = insert_set(database, "payments")
    seed_secret(database, set_id, "edge-key", b"fake-key-pem")
    seed_secret(database, set_id, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    return set_id


def test_rewrap_moves_every_version_to_the_active_key_and_keeps_the_values(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    before = rows(database, "SELECT secret_id, ciphertext, nonce FROM secret_versions ORDER BY secret_id")
    assert cli.main(["rewrap-secrets", "--config", config(tmp_path, database, issuer, gatewayd_bin)]) == 0
    out = capsys.readouterr().out
    assert "already under the active key: 0" in out and "rewrapped: 2" in out and "failed: 0" in out
    assert rows(database, "SELECT secret_id, ciphertext, nonce FROM secret_versions ORDER BY secret_id") == before
    assert {r[0] for r in rows(database, "SELECT kek_id FROM secret_versions")} == {"kek-new"}
    [(ciphertext, nonce, wrapped, wrap_nonce, kek_id)] = rows(
        database, "SELECT ciphertext, nonce, wrapped_key, wrap_nonce, kek_id FROM secret_versions WHERE secret_id = 'edge-key'"
    )
    only_new = FileKeyWrap({"kek-new": NEW}, "kek-new")
    sealed = Sealed(bytes(ciphertext), bytes(nonce), bytes(wrapped), bytes(wrap_nonce), kek_id)
    assert only_new.open(sealed, aad=value_aad(UUID(stored), "edge-key", 1, "tls_private_key")) == b"fake-key-pem"


def test_a_second_run_has_nothing_to_do(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = config(tmp_path, database, issuer, gatewayd_bin)
    assert cli.main(["rewrap-secrets", "--config", path]) == 0
    capsys.readouterr()
    assert cli.main(["rewrap-secrets", "--config", path]) == 0
    out = capsys.readouterr().out
    assert "already under the active key: 2" in out and "rewrapped: 0" in out


def test_a_dry_run_changes_nothing(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["rewrap-secrets", "--dry-run", "--config", config(tmp_path, database, issuer, gatewayd_bin)]) == 0
    assert "would rewrap: 2" in capsys.readouterr().out
    assert {r[0] for r in rows(database, "SELECT kek_id FROM secret_versions")} == {"kek-test"}


def test_a_version_under_a_key_that_is_not_configured_is_reported_and_the_others_still_move(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    execute(database, "UPDATE secret_versions SET kek_id = 'kek-gone' WHERE secret_id = 'edge-cert'")
    assert cli.main(["rewrap-secrets", "--config", config(tmp_path, database, issuer, gatewayd_bin)]) == 1
    out = capsys.readouterr().out
    assert "rewrapped: 1" in out and "failed: 1" in out
    assert rows(database, "SELECT secret_id, kek_id FROM secret_versions ORDER BY secret_id") == [
        ("edge-cert", "kek-gone"),
        ("edge-key", "kek-new"),
    ]


def test_a_key_file_with_the_right_id_and_the_wrong_bytes_fails_and_writes_nothing(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mistyped or swapped key file must not look like a rotation: every wrapping fails to open, the exit
    code says so, and no row changes."""
    before = rows(database, "SELECT secret_id, wrapped_key, wrap_nonce, kek_id FROM secret_versions ORDER BY secret_id")
    path = config(tmp_path, database, issuer, gatewayd_bin, old_bytes=bytes(reversed(OLD)))
    assert cli.main(["rewrap-secrets", "--config", path]) == 1
    out = capsys.readouterr().out
    assert "rewrapped: 0" in out and "failed: 2" in out
    assert rows(database, "SELECT secret_id, wrapped_key, wrap_nonce, kek_id FROM secret_versions ORDER BY secret_id") == before


def test_an_interrupted_run_resumes_where_it_stopped(database: str, stored: str) -> None:
    """Each version is its own statement in autocommit mode, so a run that dies half way leaves some versions
    moved and the rest as they were, and the next run does exactly the rest (it selects by `kek_id <> active`)."""

    class Dies(FileKeyWrap):
        calls = 0

        def rewrap(self, sealed: Sealed) -> Sealed:
            Dies.calls += 1
            if Dies.calls == 2:
                raise RuntimeError("interrupted")
            return super().rewrap(sealed)

    keks = {"kek-test": OLD, "kek-new": NEW}
    with psycopg.connect(database, autocommit=True) as conn:
        with pytest.raises(RuntimeError):
            rewrap_all(conn, Dies(keks, "kek-new"), batch=1)
        assert sorted(r[0] for r in rows(database, "SELECT kek_id FROM secret_versions")) == ["kek-new", "kek-test"]
        result = rewrap_all(conn, FileKeyWrap(keks, "kek-new"), batch=1)
    assert (result.current, result.rewrapped, result.failed) == (1, 1, 0)
    assert {r[0] for r in rows(database, "SELECT kek_id FROM secret_versions")} == {"kek-new"}


def test_a_rewrap_neither_waits_for_a_publish_nor_changes_what_it_pinned(database: str, stored: str) -> None:
    """A publish holds its secret rows `FOR SHARE` and writes pins (id, version, value digest). The rewrap
    writes only the key wrapping of `secret_versions`: it does not wait for that lock, and the pinned digests
    do not move."""
    from conftest import example_document, publish_document

    publish_document(database, stored, example_document(), pins=(("edge-key", 1), ("edge-cert", 1)))
    pins_before = rows(database, "SELECT secret_id, version, sha256 FROM revision_secrets ORDER BY secret_id")
    with psycopg.connect(database) as publisher:
        publisher.execute("SELECT secret_id FROM secrets WHERE set_id = %s ORDER BY secret_id FOR SHARE", (stored,))
        with psycopg.connect(database, autocommit=True) as conn:
            conn.execute("SET lock_timeout = '1s'")
            result = rewrap_all(conn, FileKeyWrap({"kek-test": OLD, "kek-new": NEW}, "kek-new"))
    assert result.rewrapped == 2
    assert rows(database, "SELECT secret_id, version, sha256 FROM revision_secrets ORDER BY secret_id") == pins_before


def test_the_output_names_no_secret(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(["rewrap-secrets", "--config", config(tmp_path, database, issuer, gatewayd_bin)])
    seen = capsys.readouterr()
    assert "edge-key" not in seen.out + seen.err and "fake-" not in seen.out + seen.err


def test_no_secrets_section_is_a_usage_error(tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = str(write_config(tmp_path, dsn=database, issuer=issuer, gatewayd=gatewayd_bin))
    assert cli.main(["rewrap-secrets", "--config", path]) == 2
    assert "no secrets section" in capsys.readouterr().err


def test_a_rewrap_tells_the_operator_to_restart_the_processes_and_a_dry_run_does_not(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = config(tmp_path, database, issuer, gatewayd_bin)
    assert cli.main(["rewrap-secrets", "--dry-run", "--config", path]) == 0
    assert "restart" not in capsys.readouterr().out
    assert cli.main(["rewrap-secrets", "--config", path]) == 0
    assert "restart gateway-control serve and gateway-control distributor" in capsys.readouterr().out
