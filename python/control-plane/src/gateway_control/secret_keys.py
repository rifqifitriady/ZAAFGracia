"""Envelope encryption for secret values (E2 spec 9.2): AES-256-GCM under a random data key per
version, the data key AES-256-GCM-wrapped under a key-encryption key (KEK) from a file. Additional
authenticated data binds a value to (set, secret id, version, kind) and a wrapped key to its KEK id,
so a row copied under another identity does not open. Python cannot wipe memory: a plaintext lives as
long as the object that holds it, which is kept short (the distributor drops it with the cache entry)."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class KeyWrapError(Exception):
    """A value or a data key could not be opened. Carries no value, key or id."""


@dataclass(frozen=True)
class Sealed:
    ciphertext: bytes = field(repr=False)
    nonce: bytes
    wrapped_key: bytes = field(repr=False)
    wrap_nonce: bytes
    kek_id: str


def value_aad(set_id: UUID, secret_id: str, version: int, kind: str) -> bytes:
    return json.dumps([str(set_id), secret_id, version, kind], separators=(",", ":")).encode()


def wrap_aad(kek_id: str) -> bytes:
    return json.dumps([kek_id, "wrap-v1"], separators=(",", ":")).encode()


class FileKeyWrap:
    """The `KeyWrap` of D4: KEKs from files. A KMS adapter implements the same three methods."""

    def __init__(self, keks: Mapping[str, bytes], active: str) -> None:
        if active not in keks:
            raise ValueError("the active key is not among the keys")
        self._keks = dict(keks)
        self.active = active

    def __repr__(self) -> str:
        return f"FileKeyWrap(active={self.active!r})"  # never the key bytes

    def _data_key(self, sealed: Sealed) -> bytes:
        kek = self._keks.get(sealed.kek_id)
        if kek is None:
            raise KeyWrapError("the key-encryption key of this value is not configured")
        try:
            return AESGCM(kek).decrypt(sealed.wrap_nonce, sealed.wrapped_key, wrap_aad(sealed.kek_id))
        except (InvalidTag, ValueError):
            raise KeyWrapError("the data key does not open") from None

    def seal(self, value: bytes, *, aad: bytes) -> Sealed:
        data_key = AESGCM.generate_key(bit_length=256)
        nonce, wrap_nonce = os.urandom(12), os.urandom(12)
        ciphertext = AESGCM(data_key).encrypt(nonce, value, aad)
        wrapped = AESGCM(self._keks[self.active]).encrypt(wrap_nonce, data_key, wrap_aad(self.active))
        return Sealed(ciphertext, nonce, wrapped, wrap_nonce, self.active)

    def open(self, sealed: Sealed, *, aad: bytes) -> bytes:
        data_key = self._data_key(sealed)
        try:
            return AESGCM(data_key).decrypt(sealed.nonce, sealed.ciphertext, aad)
        except (InvalidTag, ValueError):
            raise KeyWrapError("the value does not open") from None

    def rewrap(self, sealed: Sealed) -> Sealed:
        """The same value under the active KEK: only the key wrapping changes."""
        data_key = self._data_key(sealed)
        wrap_nonce = os.urandom(12)
        wrapped = AESGCM(self._keks[self.active]).encrypt(wrap_nonce, data_key, wrap_aad(self.active))
        return Sealed(sealed.ciphertext, sealed.nonce, wrapped, wrap_nonce, self.active)
