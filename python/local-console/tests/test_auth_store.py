from __future__ import annotations

import stat
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from conftest import FAST_HASHER, NEW_PASSWORD

from zaaf_console.auth_store import (
    DEFAULT_PASSWORD,
    AuthStore,
    InvalidCurrentPassword,
    PasswordPolicyError,
)
from zaaf_console.files import read_json


@pytest.fixture
def store(tmp_path: Path) -> AuthStore:
    return AuthStore.open(tmp_path, FAST_HASHER)


def test_first_start_creates_admin_with_default_password_that_must_change(store: AuthStore, tmp_path: Path) -> None:
    record = read_json(tmp_path / "auth.json")
    assert record["username"] == "admin"
    assert record["password_hash"].startswith("$argon2id$")
    assert DEFAULT_PASSWORD not in (tmp_path / "auth.json").read_text()
    assert record["must_change_password"] is True
    assert stat.S_IMODE((tmp_path / "auth.json").stat().st_mode) == 0o600
    assert store.verify("admin", "admin123") is not None


def test_production_hasher_is_argon2id(tmp_path: Path) -> None:
    AuthStore.open(tmp_path)
    assert read_json(tmp_path / "auth.json")["password_hash"].startswith("$argon2id$")


def test_verify_rejects_wrong_password_and_unknown_user(store: AuthStore) -> None:
    assert store.verify("admin", "wrong") is None
    assert store.verify("root", "admin123") is None


@pytest.mark.parametrize(
    ("new", "message"),
    [
        ("short-pass1", "at least 12 characters"),
        ("admin123", "at least 12 characters"),
    ],
)
def test_password_policy(store: AuthStore, new: str, message: str) -> None:
    with pytest.raises(PasswordPolicyError, match=message):
        store.change_password("admin123", new)


def test_new_password_cannot_equal_current_one(store: AuthStore) -> None:
    store.change_password("admin123", NEW_PASSWORD)
    with pytest.raises(PasswordPolicyError, match="different from the current password"):
        store.change_password(NEW_PASSWORD, NEW_PASSWORD)


def test_change_requires_current_password(store: AuthStore) -> None:
    with pytest.raises(InvalidCurrentPassword):
        store.change_password("nope", NEW_PASSWORD)


def test_change_clears_the_flag_and_replaces_the_password(store: AuthStore) -> None:
    user = store.change_password("admin123", NEW_PASSWORD)
    assert user.must_change_password is False
    assert store.user().must_change_password is False
    assert store.verify("admin", "admin123") is None
    assert store.verify("admin", NEW_PASSWORD) is not None


def test_reset_restores_default_and_forces_change(store: AuthStore) -> None:
    store.change_password("admin123", NEW_PASSWORD)
    store.reset()
    assert store.user().must_change_password is True
    assert store.verify("admin", "admin123") is not None


def test_lone_surrogates_are_rejected_not_raised(store: AuthStore) -> None:
    assert store.verify("admin", "bad\ud800password") is None
    assert store.verify("ad\udc80min", "admin123") is None
    assert store.verify("ad\udc80min", "bad\ud800password") is None


def test_surrogate_in_current_password_is_an_invalid_current_password(store: AuthStore) -> None:
    with pytest.raises(InvalidCurrentPassword):
        store.change_password("bad\ud800password", NEW_PASSWORD)


def test_surrogate_in_new_password_is_a_policy_error(store: AuthStore) -> None:
    with pytest.raises(PasswordPolicyError, match="invalid characters"):
        store.change_password("admin123", "long enough \ud800 password")
    assert store.verify("admin", "admin123") is not None  # nothing was written


def test_surrogate_password_still_runs_the_hash_check(tmp_path: Path) -> None:
    class CountingHasher(PasswordHasher):
        calls = 0

        def verify(self, hash: str | bytes, password: str | bytes) -> bool:  # noqa: A002
            CountingHasher.calls += 1
            return super().verify(hash, password)

    counting = CountingHasher(time_cost=1, memory_cost=8, parallelism=1)
    store = AuthStore.open(tmp_path, counting)
    CountingHasher.calls = 0
    assert store.verify("admin", "bad\ud800password") is None
    assert CountingHasher.calls == 2  # the failed str attempt plus the bytes fallback that pays the hash cost
