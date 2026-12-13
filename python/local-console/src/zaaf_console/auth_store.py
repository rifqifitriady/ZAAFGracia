"""The single local administrator: argon2id hash and the must-change-password flag in auth.json."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from zaaf_console.files import read_json, write_json_private

AUTH_FILE = "auth.json"
DEFAULT_USERNAME = "admin"
DEFAULT_PASSWORD = "admin123"
MIN_PASSWORD_LENGTH = 12


class PasswordPolicyError(ValueError):
    """The new password is not allowed. The message is safe to show to the user."""


class InvalidCurrentPassword(Exception):
    """The current password given to a password change is wrong."""


@dataclass(frozen=True)
class User:
    username: str
    must_change_password: bool


class AuthStore:
    """Reads auth.json on every call, so `zaaf-console reset-password` applies to a running server."""

    def __init__(self, path: Path, hasher: PasswordHasher | None = None) -> None:
        self._path = path
        self._hasher = hasher or PasswordHasher()  # argon2id with the RFC 9106 low-memory profile

    @classmethod
    def open(cls, state_dir: Path, hasher: PasswordHasher | None = None) -> AuthStore:
        """Opens STATE_DIR/auth.json, creating it with the default password on first start."""
        store = cls(state_dir / AUTH_FILE, hasher)
        if not store._path.exists():
            store.reset()
        return store

    def reset(self) -> None:
        """Sets the default password again and forces a change at the next sign-in."""
        self._write(self._hasher.hash(DEFAULT_PASSWORD), must_change_password=True)

    def user(self) -> User:
        record = read_json(self._path)
        return User(record["username"], bool(record["must_change_password"]))

    def verify(self, username: str, password: str) -> User | None:
        """Returns the user when both match. The hash is always checked, so timing does not reveal the username."""
        record = read_json(self._path)
        password_ok = self._password_matches(record["password_hash"], password)
        name_ok = hmac.compare_digest(_as_bytes(username), record["username"].encode("utf-8"))
        if not (password_ok and name_ok):
            return None
        return User(record["username"], bool(record["must_change_password"]))

    def change_password(self, current_password: str, new_password: str) -> User:
        record = read_json(self._path)
        if not self._password_matches(record["password_hash"], current_password):
            raise InvalidCurrentPassword()
        try:
            new_password.encode("utf-8")
        except UnicodeError:  # a lone surrogate cannot be hashed
            raise PasswordPolicyError("The new password contains invalid characters.") from None
        if len(new_password) < MIN_PASSWORD_LENGTH:
            raise PasswordPolicyError(f"The new password must be at least {MIN_PASSWORD_LENGTH} characters long.")
        # Explicit, so a future change to the minimum length can never allow the default again.
        if new_password == DEFAULT_PASSWORD:
            raise PasswordPolicyError("The new password cannot be the default password.")
        if new_password == current_password:
            raise PasswordPolicyError("The new password must be different from the current password.")
        self._write(self._hasher.hash(new_password), must_change_password=False)
        return User(record["username"], False)

    def _password_matches(self, password_hash: str, password: str) -> bool:
        try:
            return self._hasher.verify(password_hash, password)
        except (VerificationError, InvalidHashError):
            return False
        except UnicodeError:
            # A lone surrogate cannot be encoded. Still pay for one hash check, so the response time
            # looks like any other wrong password, and never match: a stored hash is always of valid text.
            try:
                self._hasher.verify(password_hash, _as_bytes(password))
            except (VerificationError, InvalidHashError):
                pass
            return False

    def _write(self, password_hash: str, *, must_change_password: bool) -> None:
        write_json_private(
            self._path,
            {
                "username": DEFAULT_USERNAME,
                "password_hash": password_hash,
                "must_change_password": must_change_password,
            },
        )


def _as_bytes(text: str) -> bytes:
    """UTF-8 bytes of `text`, tolerating lone surrogates (those bytes are not valid UTF-8, so never equal real input)."""
    return text.encode("utf-8", "surrogatepass")
