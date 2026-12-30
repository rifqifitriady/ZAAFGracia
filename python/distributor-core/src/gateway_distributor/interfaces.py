"""The interfaces between the core and its host (K1 spec §4.3). Each has a trivial in-memory double in
`gateway_distributor.testing`.

The host pushes changes into the core instead of the core subscribing: when a set's snapshots change,
the host calls `SessionRegistry.offer(view)`; when a pass replaced or dropped a set's view, it calls
`SessionRegistry.retract(set_id, current)`. A stream that opens asks `SnapshotSource.current(set_id)`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.snapshot import PinnedSecret, PinRef, SetSnapshot, SetView

if TYPE_CHECKING:
    from gateway_distributor.sessions import Session


class SnapshotSource(Protocol):
    """Where snapshots come from. The secret bundle is part of it: a `SetSnapshot` carries the pins of
    its revision, and the `SecretProvider` opens their values when a message is built."""

    async def current(self, set_id: UUID) -> SetView | None:
        """The set's view as the source holds it now (a stream that just opened gets this), or None
        when the set has nothing to send. May raise; the stream then ends with the error's status."""


class NodeRegistry(Protocol):
    """Which set a node belongs to."""

    async def registered_set(self, node_id: str) -> UUID | None:
        """The set `node_id` is registered to, or None. May raise `SourceError`; the core answers
        `UNAVAILABLE <code>`."""


class StatusSink(Protocol):
    """What the host records about a stream. Every method may raise `SourceError`: a failure at
    `accepted`, `compatibility`, `held`, `sent` or `result` ends the stream with `UNAVAILABLE <code>`, a
    failure at `closed` is logged."""

    async def accepted(self, session: Session) -> bool:
        """The stream passed the Hello checks. False refuses it with `PERMISSION_DENIED node_not_registered`
        (the node was removed or moved meanwhile)."""

    async def sent(self, session: Session, snapshot: SetSnapshot) -> None: ...

    async def compatibility(self, session: Session, missing: list[str]) -> None: ...

    async def held(self, session: Session, reason: str | None) -> None: ...

    async def result(self, session: Session, snapshot: SetSnapshot, result: pb.ApplyResult) -> None: ...

    async def closed(self, session: Session) -> None: ...


class SourceGate(Protocol):
    """Consulted as soon as a stream's identity is known (before the registry is asked and before the
    `Hello` is read), at every heartbeat tick, before every snapshot is offered, sent or sent again, and before
    every message of a host's lanes is written. Always true in the control plane."""

    def serving(self) -> bool:
        """False: this process is not the one to serve streams (a standby). A `Hello` is refused with
        `UNAVAILABLE not_leader`, and an open stream ends the same way at its next heartbeat tick or its next offer."""

    def healthy(self) -> bool:
        """False: the source cannot be trusted to be current. A `Hello` is refused with `UNAVAILABLE
        source_unhealthy`, and an open stream ends the same way at its next heartbeat tick or its next offer,
        sending nothing."""


class SecretProvider(Protocol):
    """Opens the secret values a snapshot pins, and says which pins are revoked."""

    def open_value(self, set_id: UUID, pinned: PinnedSecret) -> bytes:
        """The value of one pin; raises `SecretOpenError` when it does not open or does not match its digest."""

    async def revoked(self, snapshot: SetSnapshot) -> Sequence[PinRef]:
        """The pins of `snapshot` that are revoked now."""


class LaneHost(Protocol):
    """A host that sends more than revisions on a stream plugs in here (the control plane: credential sets). The core
    calls it at fixed points of a stream's loop and never looks inside: per-stream state lives in
    `Session.lane_state`, and the host asks for a turn of the loop with `Session.poke_lane()`. Every method of
    `NoLanes` does nothing."""

    def open(self, session: Session) -> None:
        """The stream was accepted; create its state."""

    def close(self, session: Session) -> None:
        """The stream ended; release what it held."""

    async def declare(self, session: Session, snapshots: Sequence[SetSnapshot]) -> None:
        """What the stream's lanes serve: the stream's newest compatible snapshot and the node's desired one, when
        compatible (one entry when they are the same; none at all is possible). Anything neither needs
        (`snapshot.needs`) is no longer served. Called before a newer snapshot is sent, and whenever the pair changes:
        a desired revision that goes back (a halted rollout) or that a retract removes."""

    async def hold_reason(self, session: Session, snapshot: SetSnapshot) -> str | None:
        """A reason `snapshot` must wait (it is recorded as `held_reason` and the snapshot is kept in
        `Session.deferred`), or None to send it. Called before every send."""

    def releasable(self, session: Session, snapshot: SetSnapshot) -> bool:
        """The deferred snapshot may be tried again now. Cheap and synchronous: the loop calls it every turn."""

    async def pump(self, session: Session, write: Callable[[pb.ControlMessage], Awaitable[None]], now: float, *, after_snapshot: bool) -> None:
        """Writes the messages the stream is owed. The loop calls it with `after_snapshot=False` before it looks for
        a snapshot to send and with True after. `write` carries the stream's write deadline."""

    def wake_at(self, session: Session, now: float) -> float | None:
        """The loop time at which the host wants a turn, or None. The loop never sleeps past it."""

    def expired(self, session: Session, now: float) -> str | None:
        """A reason to end the stream now (`DEADLINE_EXCEEDED <reason>`), or None."""

    async def on_message(self, session: Session, message: pb.NodeMessage, now: float) -> str | None:
        """A message the core does not own (anything but `hello` and `apply_result`). A reason ends the stream
        (`UNAVAILABLE <reason>`)."""


class NoLanes:
    """The lanes of a host that sends only revisions."""

    def open(self, session: Session) -> None:
        return None

    def close(self, session: Session) -> None:
        return None

    async def declare(self, session: Session, snapshots: Sequence[SetSnapshot]) -> None:
        return None

    async def hold_reason(self, session: Session, snapshot: SetSnapshot) -> str | None:
        return None

    def releasable(self, session: Session, snapshot: SetSnapshot) -> bool:
        return False

    async def pump(self, session: Session, write: Callable[[pb.ControlMessage], Awaitable[None]], now: float, *, after_snapshot: bool) -> None:
        return None

    def wake_at(self, session: Session, now: float) -> float | None:
        return None

    def expired(self, session: Session, now: float) -> str | None:
        return None

    async def on_message(self, session: Session, message: pb.NodeMessage, now: float) -> str | None:
        return None


class AlwaysServing:
    """The gate of a host with one process and one source: always serving, always healthy."""

    def serving(self) -> bool:
        return True

    def healthy(self) -> bool:
        return True
