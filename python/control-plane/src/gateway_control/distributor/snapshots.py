"""A set's newest snapshot, built from `revisions` and `set_epochs` (C2 spec §5.1, §7.3).

C3 (§8): `Snapshot.max_stale_seconds` is the revision's limit (0 when it has none), and a limit adds
`managed_staleness` to `required_capabilities`."""

from __future__ import annotations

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
    max_stale_seconds: int | None = None

    @property
    def snapshot_id(self) -> str:
        return f"{self.set_id}/{self.epoch}/{self.generation}"

    @property
    def key(self) -> tuple[int, int, bytes]:
        """What identifies the snapshot in the database: (epoch, generation, content sha256)."""
        return (self.epoch, self.generation, self.sha256)

    def message(self) -> pb.ControlMessage:
        """The C1 canonical bytes, byte for byte. No secrets and no minimum version (C3 §8)."""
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
                max_stale_seconds=self.max_stale_seconds or 0,
            )
        )


async def load_current(conn: Connection, set_id: UUID) -> SetSnapshot | None:
    """The newest revision with the current epoch; None before the first publish. Raises
    DigestMismatch when the stored document does not hash to `content_sha256`."""
    cursor = await conn.execute(
        """SELECT e.epoch, r.generation, r.content_sha256, r.document, r.max_stale_seconds
           FROM set_epochs e
           LEFT JOIN LATERAL (SELECT generation, content_sha256, document, max_stale_seconds FROM revisions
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
        required=tuple(required_capabilities(parsed, max_stale_seconds=row["max_stale_seconds"])),
        max_stale_seconds=row["max_stale_seconds"],
    )


async def current_keys(conn: Connection, set_ids: list[UUID]) -> dict[UUID, tuple[int, int, bytes]]:
    """(epoch, newest generation, content sha256) of each set, read without the documents. A set
    with no revision (never published, or a restore removed them all) or no row is absent."""
    cursor = await conn.execute(
        """SELECT e.set_id, e.epoch, r.generation, r.content_sha256
           FROM set_epochs e
           JOIN LATERAL (SELECT generation, content_sha256 FROM revisions
                         WHERE set_id = e.set_id ORDER BY generation DESC LIMIT 1) r ON true
           WHERE e.set_id = ANY(%s)""",
        (set_ids,),
    )
    return {
        row["set_id"]: (int(row["epoch"]), int(row["generation"]), bytes(row["content_sha256"]))
        for row in await cursor.fetchall()
    }
