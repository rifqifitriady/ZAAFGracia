"""In-memory doubles of the core's interfaces, for the core's own tests and for a host's tests (the
Kubernetes controller will use them to test its adapter without a cluster). Nothing here is used at runtime."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from gateway_distributor.errors import SourceError
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.snapshot import PinnedSecret, PinRef, SecretOpenError, SetSnapshot

if TYPE_CHECKING:
    from gateway_distributor.sessions import Session


@dataclass(frozen=True)
class MemoryView:
    """A `SetView` over fixed snapshots: `default` for every node, `per_node` for the named ones
    (`None` there means "offer that node nothing")."""

    set_id: UUID
    default: SetSnapshot | None = None
    per_node: Mapping[str, SetSnapshot | None] = field(default_factory=dict)

    def desired(self, node_id: str) -> SetSnapshot | None:
        return self.per_node[node_id] if node_id in self.per_node else self.default


class MemorySource:
    """A `SnapshotSource` holding one view per set. `fail` makes `current` raise `SourceError(fail)`."""

    def __init__(self, *views: MemoryView) -> None:
        self.views: dict[UUID, MemoryView] = {view.set_id: view for view in views}
        self.fail: str | None = None

    async def current(self, set_id: UUID) -> MemoryView | None:
        if self.fail is not None:
            raise SourceError(self.fail)
        return self.views.get(set_id)


class MemoryRegistry:
    """A `NodeRegistry` over a dict. `fail` makes `registered_set` raise `SourceError(fail)`."""

    def __init__(self, nodes: Mapping[str, UUID] | None = None) -> None:
        self.nodes: dict[str, UUID] = dict(nodes or {})
        self.fail: str | None = None

    async def registered_set(self, node_id: str) -> UUID | None:
        if self.fail is not None:
            raise SourceError(self.fail)
        return self.nodes.get(node_id)


class RecordingStatus:
    """A `StatusSink` that records `(event, node_id, detail)` and accepts every stream unless
    `accept` is False."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, Any]] = []
        self.accept = True

    def names(self) -> list[str]:
        return [event for event, _, _ in self.events]

    async def accepted(self, session: Session) -> bool:
        self.events.append(("accepted", session.node_id, None))
        return self.accept

    async def sent(self, session: Session, snapshot: SetSnapshot) -> None:
        self.events.append(("sent", session.node_id, snapshot.snapshot_id))

    async def compatibility(self, session: Session, missing: list[str]) -> None:
        self.events.append(("compatibility", session.node_id, list(missing)))

    async def held(self, session: Session, reason: str | None) -> None:
        self.events.append(("held", session.node_id, reason))

    async def result(self, session: Session, snapshot: SetSnapshot, result: pb.ApplyResult) -> None:
        self.events.append(("result", session.node_id, (snapshot.snapshot_id, result.status)))

    async def closed(self, session: Session) -> None:
        self.events.append(("closed", session.node_id, None))


class ToggleGate:
    """A `SourceGate` whose answers a test flips."""

    def __init__(self, *, serving: bool = True, healthy: bool = True) -> None:
        self._serving, self._healthy = serving, healthy

    def serving(self) -> bool:
        return self._serving

    def healthy(self) -> bool:
        return self._healthy

    def set(self, *, serving: bool | None = None, healthy: bool | None = None) -> None:
        if serving is not None:
            self._serving = serving
        if healthy is not None:
            self._healthy = healthy


@dataclass(frozen=True)
class MemoryPinRef:
    secret_id: str
    version: int
    sha256: bytes


@dataclass(frozen=True)
class MemoryPin:
    """A `PinnedSecret` that carries its value; `MemorySecrets` opens it."""

    pin: PinRef
    media_type: str = "application/octet-stream"
    value: bytes = b""


class MemorySecrets:
    """A `SecretProvider` over `MemoryPin`s. `revoked_ids` names `(secret_id, version)` pairs to report
    revoked; `broken` names ids whose value does not open."""

    def __init__(self) -> None:
        self.revoked_ids: set[tuple[str, int]] = set()
        self.broken: set[str] = set()
        self.opened: list[str] = []

    def open_value(self, set_id: UUID, pinned: PinnedSecret) -> bytes:
        if pinned.pin.secret_id in self.broken or not isinstance(pinned, MemoryPin):
            raise SecretOpenError(pinned.pin.secret_id, pinned.pin.version)
        self.opened.append(pinned.pin.secret_id)
        return pinned.value

    async def revoked(self, snapshot: SetSnapshot) -> list[PinRef]:
        return [p.pin for p in snapshot.pins if (p.pin.secret_id, p.pin.version) in self.revoked_ids]


def snapshot_of(
    set_id: UUID,
    generation: int,
    *,
    epoch: int = 1,
    document: bytes = b"{}",
    required: tuple[str, ...] = ("routing", "managed"),
    pins: tuple[MemoryPin, ...] = (),
    source_prefix: str = "control-plane",
    max_stale_seconds: int | None = None,
) -> SetSnapshot:
    """A snapshot of `document` whose digest is computed from it."""
    digest = hashlib.sha256(document).digest()
    return SetSnapshot(set_id, epoch, generation, digest, document, required, max_stale_seconds, pins, source_prefix)
