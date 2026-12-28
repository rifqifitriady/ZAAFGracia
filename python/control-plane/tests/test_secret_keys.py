"""The key-encryption key, the envelope around a secret value, the `secrets` setting and migration 0004."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from conftest import execute, insert_set, rows

from gateway_control.secret_keys import FileKeyWrap, KeyWrapError, value_aad
from gateway_control.settings import ConfigError, SecretsSettings, Settings, load_keks

KEK_A = bytes(range(32))
KEK_B = bytes(range(1, 33))


def wrap(**keks: bytes) -> FileKeyWrap:
    return FileKeyWrap(keks or {"kek-a": KEK_A}, next(iter(keks or {"kek-a": 0})))


def test_a_sealed_value_round_trips_and_hides_the_value() -> None:
    keys = wrap()
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    sealed = keys.seal(b"fake-private-key-value", aad=aad)
    assert b"fake-private" not in sealed.ciphertext
    assert sealed.kek_id == "kek-a" and len(sealed.nonce) == 12 and len(sealed.wrap_nonce) == 12
    assert keys.open(sealed, aad=aad) == b"fake-private-key-value"


def test_every_seal_uses_fresh_nonces_and_a_fresh_data_key() -> None:
    keys = wrap()
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    first, second = keys.seal(b"same", aad=aad), keys.seal(b"same", aad=aad)
    assert first.nonce != second.nonce and first.wrap_nonce != second.wrap_nonce
    assert first.wrapped_key != second.wrapped_key and first.ciphertext != second.ciphertext


def test_a_row_copied_under_another_identity_does_not_open() -> None:
    keys = wrap()
    set_id = uuid4()
    sealed = keys.seal(b"value", aad=value_aad(set_id, "edge-key", 1, "tls_private_key"))
    for other in (
        value_aad(uuid4(), "edge-key", 1, "tls_private_key"),
        value_aad(set_id, "other-key", 1, "tls_private_key"),
        value_aad(set_id, "edge-key", 2, "tls_private_key"),
        value_aad(set_id, "edge-key", 1, "tls_certificate"),
    ):
        with pytest.raises(KeyWrapError):
            keys.open(sealed, aad=other)


def test_a_wrong_or_unknown_kek_does_not_open() -> None:
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    sealed = wrap(**{"kek-a": KEK_A}).seal(b"value", aad=aad)
    with pytest.raises(KeyWrapError):
        FileKeyWrap({"kek-a": KEK_B}, "kek-a").open(sealed, aad=aad)
    with pytest.raises(KeyWrapError):
        FileKeyWrap({"kek-b": KEK_B}, "kek-b").open(sealed, aad=aad)


def test_rewrap_moves_the_data_key_to_the_active_kek_and_keeps_the_value() -> None:
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    old = FileKeyWrap({"kek-a": KEK_A}, "kek-a")
    sealed = old.seal(b"value", aad=aad)
    both = FileKeyWrap({"kek-a": KEK_A, "kek-b": KEK_B}, "kek-b")
    moved = both.rewrap(sealed)
    assert moved.kek_id == "kek-b" and moved.ciphertext == sealed.ciphertext and moved.nonce == sealed.nonce
    assert both.open(moved, aad=aad) == b"value"
    with pytest.raises(KeyWrapError):
        FileKeyWrap({"kek-a": KEK_A}, "kek-a").open(moved, aad=aad)


def test_an_error_never_carries_the_value_or_a_key() -> None:
    keys = wrap()
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    sealed = keys.seal(b"canary-value", aad=aad)
    with pytest.raises(KeyWrapError) as caught:
        keys.open(sealed, aad=b"other")
    assert "canary" not in str(caught.value) and "canary" not in repr(caught.value)


def test_a_malformed_row_is_a_key_wrap_error_and_nothing_prints_a_key() -> None:
    keys = wrap()
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    sealed = keys.seal(b"canary-value", aad=aad)
    for broken in (
        sealed_with(sealed, nonce=b"short"),
        sealed_with(sealed, wrap_nonce=b"short"),
        sealed_with(sealed, ciphertext=b""),
        sealed_with(sealed, wrapped_key=b"short"),
    ):
        with pytest.raises(KeyWrapError):
            keys.open(broken, aad=aad)
    shown = repr(keys) + repr(sealed)
    assert KEK_A.hex() not in shown and repr(KEK_A) not in shown and "canary" not in shown
    assert repr(sealed.ciphertext) not in shown and repr(sealed.wrapped_key) not in shown


def sealed_with(sealed: Any, **changes: Any) -> Any:
    from dataclasses import replace

    return replace(sealed, **changes)


# --- the setting ---------------------------------------------------------------------------------


def write_kek(directory: Path, name: str = "kek.key", *, mode: int = 0o600, data: bytes = KEK_A) -> Path:
    path = directory / name
    path.write_bytes(data)
    path.chmod(mode)
    return path


def section(path: Path) -> dict[str, Any]:
    return {"keks": {"kek-a": str(path)}, "active": "kek-a"}


def test_no_section_means_no_secret_store(make_settings: Callable[..., Settings]) -> None:
    assert make_settings().secrets is None


def test_the_section_is_parsed(make_settings: Callable[..., Settings], tmp_path: Path) -> None:
    settings = make_settings(secrets=section(write_kek(tmp_path)))
    assert settings.secrets is not None and settings.secrets.active == "kek-a"
    assert load_keks(settings.secrets) == {"kek-a": KEK_A}


def test_the_fixture_section_loads(make_settings: Callable[..., Settings], secrets_section: dict[str, Any]) -> None:
    settings = make_settings(secrets=secrets_section)
    assert settings.secrets is not None and load_keks(settings.secrets) == {"kek-test": KEK_A}


@pytest.mark.parametrize(
    "value",
    [
        {"keks": {}, "active": "kek-a"},
        {"keks": {"Kek_A": "/x"}, "active": "Kek_A"},
        {"keks": {"kek-a": "/x"}, "active": "kek-b"},
        {"keks": {"kek-a": "/x"}},
        {"keks": {"kek-a": "/x"}, "active": "kek-a", "extra": 1},
        {"keks": {"kek-a": ""}, "active": "kek-a"},
        "nope",
    ],
)
def test_a_malformed_section_is_refused(make_settings: Callable[..., Settings], value: Any) -> None:
    with pytest.raises(ConfigError):
        make_settings(secrets=value)


def test_the_key_file_must_be_private_owned_and_32_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def check(path: Path) -> None:
        load_keks(SecretsSettings({"kek-a": path}, "kek-a"))

    check(write_kek(tmp_path, "ok"))
    check(write_kek(tmp_path, "ro", mode=0o400))
    for mode in (0o640, 0o644, 0o660):
        with pytest.raises(ConfigError, match="mode"):
            check(write_kek(tmp_path, f"m{mode:o}", mode=mode))
    with pytest.raises(ConfigError, match="32 bytes"):
        check(write_kek(tmp_path, "short", data=b"x" * 31))
    with pytest.raises(ConfigError, match="32 bytes"):
        check(write_kek(tmp_path, "long", data=b"x" * 33))
    with pytest.raises(ConfigError, match="regular file"):
        check(tmp_path)
    with pytest.raises(ConfigError, match="cannot be read"):
        check(tmp_path / "missing")
    link = tmp_path / "link"
    link.symlink_to(write_kek(tmp_path, "target"))
    with pytest.raises(ConfigError, match="cannot be read"):
        check(link)  # a symbolic link is never followed
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(tmp_path).st_uid + 1)
    with pytest.raises(ConfigError, match="owned"):
        check(write_kek(tmp_path, "mine"))


def test_a_pipe_at_the_key_path_is_refused_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ConfigError, match="regular file"):
        load_keks(SecretsSettings({"kek-a": fifo}, "kek-a"))


def test_a_setting_error_never_echoes_the_path_or_the_key(tmp_path: Path) -> None:
    path = write_kek(tmp_path, "secret-name-xyz", mode=0o644, data=b"canary" * 5 + b"xx")
    with pytest.raises(ConfigError) as caught:
        load_keks(SecretsSettings({"kek-a": path}, "kek-a"))
    assert "secret-name-xyz" not in str(caught.value) and "canary" not in str(caught.value)


def test_an_unreadable_key_file_error_carries_no_cause_with_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "missing-key-path-xyz"
    with pytest.raises(ConfigError) as caught:
        load_keks(SecretsSettings({"kek-a": missing}, "kek-a"))
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert "missing-key-path-xyz" not in str(caught.value) and "kek-a" in str(caught.value)


def test_the_settings_repr_shows_no_key_file_path(tmp_path: Path) -> None:
    settings = SecretsSettings({"kek-a": tmp_path / "kek-path-xyz"}, "kek-a")
    assert "kek-path-xyz" not in repr(settings)


def test_the_app_builds_its_key_wrap_from_the_section(make_app: Callable[..., Any], make_settings: Callable[..., Settings], secrets_section: dict[str, Any]) -> None:
    assert make_app().state.services.key_wrap is None
    wrapped = make_app(settings=make_settings(secrets=secrets_section)).state.services.key_wrap
    assert wrapped is not None and wrapped.active == "kek-test"
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    assert wrapped.open(wrapped.seal(b"value", aad=aad), aad=aad) == b"value"


# --- migration 0004 ------------------------------------------------------------------------------


def test_the_tables_exist_and_the_pins_are_append_only(database: str) -> None:
    names = {r[0] for r in rows(database, "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
    assert {"secrets", "secret_versions", "revision_secrets"} <= names
    set_id = insert_set(database, "tables")
    execute(database, "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, 'edge-key', 'tls_private_key', 't')", (set_id,))
    execute(
        database,
        """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id, created_by)
           VALUES (%s, 'edge-key', 1, 'application/x-pem-file', %s, %s, %s, %s, %s, 'kek-a', 't')""",
        (set_id, b"\x01" * 32, b"c" * 17, b"n" * 12, b"w" * 48, b"m" * 12),
    )
    with pytest.raises(psycopg.errors.CheckViolation):  # a wrapped 32-byte key is exactly 48 bytes
        execute(
            database,
            """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id, created_by)
               VALUES (%s, 'edge-key', 2, 'application/octet-stream', %s, %s, %s, %s, %s, 'kek-a', 't')""",
            (set_id, b"\x01" * 32, b"c" * 17, b"n" * 12, b"w", b"m" * 12),
        )
    with pytest.raises(psycopg.errors.RestrictViolation):
        execute(database, "UPDATE secret_versions SET ciphertext = %s WHERE set_id = %s", (b"changed", set_id))
    execute(database, "UPDATE secret_versions SET retired_at = now() WHERE set_id = %s", (set_id,))
    with pytest.raises(psycopg.errors.RestrictViolation):
        execute(database, "UPDATE secret_versions SET sha256 = %s WHERE set_id = %s", (b"\x02" * 32, set_id))
    with pytest.raises(psycopg.errors.CheckViolation):
        execute(database, "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, 'Bad_Id', 'tls_private_key', 't')", (set_id,))
    with pytest.raises(psycopg.errors.CheckViolation):
        execute(database, "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, 'ok-id', 'unknown', 't')", (set_id,))
    execute(database, "INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('held-1', %s, 't', 't')", (set_id,))
    execute(database, "INSERT INTO node_status (node_id, held_reason) VALUES ('held-1', 'secret_revoked')")
    for reason in ("secret_provider_missing", "secret_unavailable", "tls_version"):
        execute(database, "UPDATE node_status SET held_reason = %s WHERE node_id = 'held-1'", (reason,))
    with pytest.raises(psycopg.errors.CheckViolation):
        execute(database, "UPDATE node_status SET held_reason = 'other' WHERE node_id = 'held-1'")


def test_the_key_wrapping_may_change_and_a_revocation_is_final(database: str) -> None:
    set_id = insert_set(database, "wrapping")
    execute(database, "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, 'edge-key', 'tls_private_key', 't')", (set_id,))
    execute(
        database,
        """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id, created_by)
           VALUES (%s, 'edge-key', 1, 'application/octet-stream', %s, %s, %s, %s, %s, 'kek-a', 't')""",
        (set_id, b"\x01" * 32, b"c" * 17, b"n" * 12, b"w" * 48, b"m" * 12),
    )
    execute(database, "UPDATE secret_versions SET wrapped_key = %s, wrap_nonce = %s, kek_id = 'kek-b' WHERE set_id = %s", (b"v" * 48, b"o" * 12, set_id))
    execute(database, "UPDATE secret_versions SET revoked_at = now(), revoked_by = 't' WHERE set_id = %s", (set_id,))
    with pytest.raises(psycopg.errors.RestrictViolation, match="final"):
        execute(database, "UPDATE secret_versions SET revoked_at = NULL WHERE set_id = %s", (set_id,))


def test_a_revocation_and_a_retirement_keep_their_time_and_actor(database: str) -> None:
    set_id = insert_set(database, "finality")
    execute(database, "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, 'edge-key', 'tls_private_key', 't')", (set_id,))
    execute(
        database,
        """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id, created_by)
           VALUES (%s, 'edge-key', 1, 'application/octet-stream', %s, %s, %s, %s, %s, 'kek-a', 't')""",
        (set_id, b"\x01" * 32, b"c" * 17, b"n" * 12, b"w" * 48, b"m" * 12),
    )
    with pytest.raises(psycopg.errors.CheckViolation):  # both or neither
        execute(database, "UPDATE secret_versions SET revoked_at = now() WHERE set_id = %s", (set_id,))
    with pytest.raises(psycopg.errors.CheckViolation):
        execute(database, "UPDATE secret_versions SET revoked_by = 'a' WHERE set_id = %s", (set_id,))
    execute(database, "UPDATE secret_versions SET retired_at = '2026-01-01T00:00:00Z' WHERE set_id = %s", (set_id,))
    execute(database, "UPDATE secret_versions SET retired_at = '2026-01-01T00:00:00Z' WHERE set_id = %s", (set_id,))  # the same value is no change
    for statement in ("retired_at = NULL", "retired_at = now()"):
        with pytest.raises(psycopg.errors.RestrictViolation, match="retirement is final"):
            execute(database, f"UPDATE secret_versions SET {statement} WHERE set_id = %s", (set_id,))
    execute(database, "UPDATE secret_versions SET revoked_at = '2026-01-02T00:00:00Z', revoked_by = 'alice' WHERE set_id = %s", (set_id,))
    for statement in ("revoked_by = 'mallory'", "revoked_at = now()", "revoked_at = NULL, revoked_by = NULL"):
        with pytest.raises(psycopg.errors.RestrictViolation, match="revocation is final"):
            execute(database, f"UPDATE secret_versions SET {statement} WHERE set_id = %s", (set_id,))
    assert rows(database, "SELECT revoked_by FROM secret_versions WHERE set_id = %s", (set_id,)) == [("alice",)]


def test_a_revision_pin_is_append_only_and_follows_its_revision_and_version(database: str) -> None:
    from conftest import publish_document

    set_id = insert_set(database, "pins")
    generation = publish_document(database, set_id, {"version": 1})
    execute(database, "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, 'edge-key', 'tls_private_key', 't')", (set_id,))
    with pytest.raises(psycopg.errors.ForeignKeyViolation):  # no such secret version
        execute(database, "INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256) VALUES (%s, %s, 'edge-key', 1, %s)", (set_id, generation, b"\x01" * 32))
    execute(
        database,
        """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id, created_by)
           VALUES (%s, 'edge-key', 1, 'application/octet-stream', %s, %s, %s, %s, %s, 'kek-a', 't')""",
        (set_id, b"\x01" * 32, b"c" * 17, b"n" * 12, b"w" * 48, b"m" * 12),
    )
    with pytest.raises(psycopg.errors.ForeignKeyViolation):  # no such revision
        execute(database, "INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256) VALUES (%s, %s, 'edge-key', 1, %s)", (set_id, generation + 1, b"\x01" * 32))
    execute(database, "INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256) VALUES (%s, %s, 'edge-key', 1, %s)", (set_id, generation, b"\x01" * 32))
    for statement in ("UPDATE revision_secrets SET version = 1", "DELETE FROM revision_secrets", "TRUNCATE revision_secrets"):
        with pytest.raises(psycopg.errors.RestrictViolation):
            execute(database, statement)


def test_an_unreadable_key_file_error_holds_no_context_either(tmp_path: Path) -> None:
    """`from None` hides the cause from a traceback but leaves it in `__context__`; an error reporter that
    walks the context would then see the operating-system error with the path. The error is raised after
    the handler, so there is nothing to walk."""
    for path in (tmp_path / "missing-key-path-xyz", tmp_path):
        with pytest.raises(ConfigError) as caught:
            load_keks(SecretsSettings({"kek-a": path}, "kek-a"))
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        assert "missing-key-path-xyz" not in repr(caught.value.args)
