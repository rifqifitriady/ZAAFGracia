"""Where the distributor gets the secret values a revision pins (E2 spec 9.3).

`SecretProvider` is the seam. `ManagedSecrets` reads the PostgreSQL tables of the control plane and
opens values with the configured key-encryption key. The plan cache keeps ciphertext only; a value
exists in plain form while one message is built and written. Python cannot wipe memory, so a value
lives until the garbage collector frees it: that is why it is never put in a long-lived structure, a
log line, an exception or a status row.

The core (`gateway_distributor.interfaces.SecretProvider`) calls `open_value` and `revoked`. The
Kubernetes source (K1) supplies its own provider: values from `Secret` objects, pins from the same
digests, `revoked` always empty."""

from __future__ import annotations

from dataclasses import replace
from typing import Protocol
from uuid import UUID

from gateway_control.distributor.plan_cache import SecretOpenError, SetPlan, SetSnapshot
from gateway_control.secret_digest import open_verified
from gateway_control.secret_keys import FileKeyWrap, KeyWrapError, value_aad
from gateway_control.store import secrets as secrets_store
from gateway_control.store.pool import Connection, Database
from gateway_control.store.secrets import Pin, SealedPin

from gateway_distributor.interfaces import SecretProvider as CoreSecretProvider


class SecretProvider(CoreSecretProvider, Protocol):
    """The core's provider interface plus what the outbox consumer needs to put the pins on a plan."""

    async def attach(self, conn: Connection, plan: SetPlan) -> SetPlan:
        """The plan with the pins of its target and baseline snapshots."""


class ManagedSecrets:
    def __init__(self, key_wrap: FileKeyWrap, db: Database) -> None:
        self.key_wrap = key_wrap
        self.db = db

    async def _pinned(self, conn: Connection, snapshot: SetSnapshot) -> SetSnapshot:
        pins = await secrets_store.sealed_pins(conn, snapshot.set_id, snapshot.generation)
        return replace(snapshot, pins=tuple(pins)) if pins else snapshot

    async def attach(self, conn: Connection, plan: SetPlan) -> SetPlan:
        target = await self._pinned(conn, plan.target)
        baseline = await self._pinned(conn, plan.baseline) if plan.baseline is not None else None
        return plan.with_pins(target, baseline)

    def open_value(self, set_id: UUID, pinned: SealedPin) -> bytes:
        """Opens the stored value and checks the bytes against the digest the revision pinned, so a value
        whose digest differs is never sent."""
        pin = pinned.pin
        try:
            return open_verified(
                self.key_wrap, pinned.sealed, aad=value_aad(set_id, pin.secret_id, pin.version, pinned.kind), sha256=pin.sha256
            )
        except KeyWrapError:
            raise SecretOpenError(pin.secret_id, pin.version) from None

    async def revoked(self, snapshot: SetSnapshot) -> list[Pin]:
        """The pins of `snapshot` whose version is revoked now, read in a transaction of its own."""
        async with self.db.connection() as conn, conn.transaction():
            return await secrets_store.revoked_among(conn, snapshot.set_id, [p.pin for p in snapshot.pins])
