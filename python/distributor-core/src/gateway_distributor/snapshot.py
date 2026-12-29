"""What the core sends to a node: one revision as a `SetSnapshot`, and the view of a set that tells
which snapshot each node should run (`SetView`).

The core never reads a database. A snapshot carries its document, its digest and the secrets its
revision pins; a pin is anything with the attributes of `PinnedSecret`, so the control plane's sealed
pins (ciphertext only) and the controller's in-memory values both fit. A value is opened only while a
message is built (`SetSnapshot.message`), never kept in a long-lived structure.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from gateway_distributor import PAYLOAD_FORMAT
from gateway_distributor.digest import secrets_sha256
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb

DEFAULT_SOURCE_PREFIX = "control-plane"


class PinRef(Protocol):
    """The identity of one pinned secret version: id, version and the SHA-256 of its value."""

    @property
    def secret_id(self) -> str: ...
    @property
    def version(self) -> int: ...
    @property
    def sha256(self) -> bytes: ...


class PinnedSecret(Protocol):
    """A pinned version as the core needs it: the pin and the media type the node is told."""

    @property
    def pin(self) -> PinRef: ...
    @property
    def media_type(self) -> str: ...


class SecretOpenError(Exception):
    """A pinned value could not be opened or does not match its pin. Carries the id and the version, never a value or a key."""

    def __init__(self, secret_id: str, version: int) -> None:
        super().__init__("a pinned secret value could not be opened")
        self.secret_id = secret_id
        self.version = version


@dataclass(frozen=True)
class SetSnapshot:
    """One revision as a node is sent it. No minimum version (C3 section 8); the secrets are the
    revision's pins: a value is opened when the message is built. `source_prefix` is the part of
    `Revision.source_id` before the colon (`control-plane` for the control plane, `kubernetes` for the
    controller)."""

    set_id: UUID
    epoch: int
    generation: int
    sha256: bytes
    document: bytes
    required: tuple[str, ...]
    max_stale_seconds: int | None = None
    pins: Sequence[PinnedSecret] = ()
    source_prefix: str = DEFAULT_SOURCE_PREFIX
    # Names of things a host's lanes must have delivered before this snapshot is sent (the control plane:
    # the key sets the document declares). Opaque to the core, which only hands them to `LaneHost`.
    needs: tuple[str, ...] = ()

    @property
    def snapshot_id(self) -> str:
        return f"{self.set_id}/{self.epoch}/{self.generation}"

    @property
    def key(self) -> tuple[int, int, bytes]:
        """What identifies the snapshot: (epoch, generation, content sha256)."""
        return (self.epoch, self.generation, self.sha256)

    @property
    def secrets_sha256(self) -> bytes:
        """Empty when the revision pins nothing; else the digest the node recomputes."""
        return secrets_sha256([(p.pin.secret_id, str(p.pin.version), p.pin.sha256) for p in self.pins])

    def message(self, open_value: Callable[[UUID, PinnedSecret], bytes] | None = None) -> pb.ControlMessage:
        """The C1 canonical bytes, byte for byte, and the pinned values when the revision has any.
        `open_value` produces one pin's value; a revision with pins and no way to open them is a fault."""
        secrets = []
        for pinned in self.pins:
            if open_value is None:
                raise SecretOpenError(pinned.pin.secret_id, pinned.pin.version)
            secrets.append(
                pb.SecretMaterial(
                    secret_id=pinned.pin.secret_id,
                    version=str(pinned.pin.version),
                    media_type=pinned.media_type,
                    value=open_value(self.set_id, pinned),
                    sha256=pinned.pin.sha256,
                )
            )
        revision = pb.Revision(
            source_id=f"{self.source_prefix}:{self.set_id}",
            epoch=str(self.epoch),
            generation=self.generation,
            snapshot_id=self.snapshot_id,
            payload_sha256=self.sha256,
        )
        return pb.ControlMessage(
            snapshot=pb.Snapshot(
                deployment_set_id=str(self.set_id),
                revision=revision,
                payload_format=PAYLOAD_FORMAT,
                runtime_config_json=self.document,
                required_capabilities=list(self.required),
                max_stale_seconds=self.max_stale_seconds or 0,
                secrets=secrets,
                secrets_sha256=self.secrets_sha256,
            )
        )


class SetView(Protocol):
    """What a host knows about one set right now. `desired(node_id)` is the snapshot that node should
    run, or None when it is to be offered nothing. A host with rollouts (the control plane) answers
    differently per node; a host without them (the controller) answers the same for every node. The
    core calls nothing else, so rollout logic never enters the stream loop."""

    @property
    def set_id(self) -> UUID: ...

    def desired(self, node_id: str) -> SetSnapshot | None: ...
