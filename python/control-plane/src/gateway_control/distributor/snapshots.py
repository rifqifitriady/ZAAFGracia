"""A set's newest snapshot, built from `revisions` and `set_epochs` (C2 spec §5.1, §7.3)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import dataclass
from uuid import UUID

from gateway_control.distributor import PAYLOAD_FORMAT
from gateway_control.distributor.capabilities import required_capabilities
from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.store.pool import Connection


class DigestMismatch(Exception):
    def __init__(self, set_id: UUID, generation: int) -> None:
        super().__init__(f"revision {generation} of {set_id} does not match its content_sha256")
        self.set_id = set_id
        self.generation = generation


@dataclass(frozen=True)
class SetSnapshot:
    set_id: UUID
    epoch: int
    generation: int
    sha256: bytes
    document: bytes
    required: tuple[str, ...]

    @property
    def snapshot_id(self) -> str:
        return f"{self.set_id}/{self.epoch}/{self.generation}"

    def with_epoch(self, epoch: int) -> SetSnapshot:
        return dataclasses.replace(self, epoch=epoch)

    def message(self) -> pb.ControlMessage:
        """The C1 canonical bytes, byte for byte. No secrets, no TTL, no minimum version in C2."""
        revision = pb.Revision(
            source_id=f"control-plane:{self.set_id}",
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
            )
        )


async def load_current(conn: Connection, set_id: UUID) -> SetSnapshot | None:
    """The newest revision with the current epoch; None before the first publish. Raises
    DigestMismatch when the stored document does not hash to `content_sha256`."""
    cursor = await conn.execute(
        """SELECT e.epoch, r.generation, r.content_sha256, r.document
           FROM set_epochs e
           LEFT JOIN LATERAL (SELECT generation, content_sha256, document FROM revisions
                              WHERE set_id = e.set_id ORDER BY generation DESC LIMIT 1) r ON true
           WHERE e.set_id = %s""",
        (set_id,),
    )
    row = await cursor.fetchone()
    if row is None or row["generation"] is None:
        return None
    document = bytes(row["document"])
    sha = bytes(row["content_sha256"])
    if hashlib.sha256(document).digest() != sha:
        raise DigestMismatch(set_id, int(row["generation"]))
    try:
        parsed = json.loads(document)
    except (ValueError, RecursionError):
        # C1 stores canonical JSON; bytes that are not are still sent as published, and the node's
        # own checks NACK them. Raising here would stop every pass at this set.
        parsed = None
    return SetSnapshot(
        set_id=set_id,
        epoch=int(row["epoch"]),
        generation=int(row["generation"]),
        sha256=sha,
        document=document,
        required=tuple(required_capabilities(parsed)),
    )
