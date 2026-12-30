"""One `Connect` stream (C2 spec §5.2, §5.3, §7.4).

The handler runs one loop per stream: messages from the node, new snapshots for the node, close
requests (superseded, unregistered, shutdown) and timers (heartbeat every 10 s, 30 s idle, 120 s
per unacknowledged snapshot, certificate `notAfter`). At most one snapshot is unacknowledged; a
newer one waits, and only the newest waiting one is sent. An offer that is not newer than what the
stream already sent or holds is dropped, so a repeated fan-out never resends a snapshot. The one
exception is owner decision D3: a snapshot NACKed only for temporary reasons is sent again on the
same stream with a doubling backoff, driven by the same loop (no task, no sleep in the handler).

A stream is offered its own node's desired snapshot from the set's view (`SetView.desired`, C3 §9),
not the set's newest revision; a node with none (outside the cohort of a first canary) is offered
nothing. The core knows nothing of rollouts: the view decides.

The constants are module attributes read at use time, so tests can shorten them.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import grpc

from gateway_distributor import PAYLOAD_FORMAT
from gateway_distributor.codes import TEMPORARY_NACK_CODES
from gateway_distributor.identity import PeerIdentity
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.snapshot import SetSnapshot, SetView

HELLO_TIMEOUT_SECONDS = 10.0
HEARTBEAT_SECONDS = 10.0
IDLE_TIMEOUT_SECONDS = 30.0
APPLY_TIMEOUT_SECONDS = 120.0
# Owner decision OD2: every write to a node has this deadline, after which the stream is closed with
# `UNAVAILABLE write_timeout`. 30 s equals the idle timeout, so a peer that stopped reading is cut
# within the same "30 s without progress" bound as one that stopped sending (spec §5.3).
WRITE_TIMEOUT_SECONDS = 30.0
# How long the closing status may take. A peer that stopped reading cannot take it (it waits behind
# the unsent data), so after this the handler ends anyway and gRPC cancels the call.
CLOSE_TIMEOUT_SECONDS = 1.0
# Counted against live stream handlers, including superseded ones that have not ended yet.
MAX_STREAMS = 1000
# Owner decision D3: a snapshot NACKed only for temporary reasons is sent again on the same stream
# after 1 s, then 2 s, 4 s ... at most 60 s; an ACK, a newer revision and a new stream restart at 1 s.
# The codes are gatewayd's managed apply outcomes `Busy`, `Timeout` and `NotReady`
# (`apps/gatewayd/src/managed.rs`, spec §3.4 and §5.2 step 6). Every other code is permanent,
# `INTERNAL` and `SHUTTING_DOWN` included.
RETRY_FIRST_SECONDS = 1.0
RETRY_MAX_SECONDS = 60.0


class Close(Exception):
    """Ends the stream with this gRPC status; `details` is the spec's code."""

    def __init__(self, code: grpc.StatusCode, details: str) -> None:
        super().__init__(details)
        self.code = code
        self.details = details


def parse_epoch(text: str) -> int | None:
    """Decimal 1..2^63-1, no leading zeros (spec §5.1)."""
    if not text or text[0] == "0" or not text.isascii() or not text.isdigit():
        return None
    value = int(text)
    return value if value <= 2**63 - 1 else None


def revision_of(revision: pb.Revision | None, set_id: UUID) -> tuple[int | None, int | None, bytes | None]:
    """(epoch, generation, sha) of a node-reported revision; Nones when unset, malformed, or not a
    revision of `set_id` (its `snapshot_id` must start with `<set_id>/`). A node moved to another set
    still reports the old set's revision until it restarts; that revision must neither raise this
    set's fence (`reported_epoch`) nor show as its active one."""
    if revision is None or not revision.snapshot_id.startswith(f"{set_id}/"):
        return (None, None, None)
    epoch = parse_epoch(revision.epoch)
    generation = revision.generation if 0 < revision.generation <= 2**63 - 1 else None
    sha = bytes(revision.payload_sha256) if len(revision.payload_sha256) == 32 else None
    if epoch is None or generation is None or sha is None:
        return (None, None, None)
    return (epoch, generation, sha)


def missing_for(snapshot: SetSnapshot, hello: pb.Hello) -> list[str]:
    """What the node lacks for this snapshot: required capability names, or `payload_format` when it
    does not accept the native format. Empty means compatible."""
    missing = [] if PAYLOAD_FORMAT in hello.supported_payload_formats else ["payload_format"]
    missing += [name for name in snapshot.required if name not in hello.capabilities]
    return missing


def is_temporary(result: pb.ApplyResult) -> bool:
    """A NACK whose every error code is temporary (and that has at least one): worth sending again."""
    return result.status != pb.APPLY_STATUS_ACK and bool(result.errors) and all(e.code in TEMPORARY_NACK_CODES for e in result.errors)


@dataclass(eq=False)
class Session:
    node_id: str
    set_id: UUID
    peer: PeerIdentity
    hello: pb.Hello
    address: str
    # Control events for the stream's loop: ("snapshot", None) when `offered` was set, ("close", Close).
    # Offers coalesce into `offered`, so the queue holds one snapshot event per pending offer; a retract that drops the
    # offer leaves its event behind, which the loop answers with nothing to take.
    events: asyncio.Queue[tuple[str, Any]] = field(default_factory=asyncio.Queue)
    offered: SetSnapshot | None = None
    in_flight: SetSnapshot | None = None
    waiting: SetSnapshot | None = None
    seen: bool = False  # received a message since the last `last_seen_at` flush
    # (epoch, generation) of the newest snapshot this stream sent, holds or found incompatible.
    newest: tuple[int, int] | None = None
    # The key of the snapshot `node_status.held_reason` is written for on this stream; None when no hold is recorded.
    held: tuple[int, int, bytes] | None = None
    # `node_status.connected_at` written on accept; the close write only touches that row version.
    connected_at: datetime | None = None
    # The `missing_capabilities` this stream last wrote; None before its first write.
    missing: list[str] | None = None
    # D3: the snapshot to send again after a temporary NACK, when (loop time), and the delay the next
    # temporary NACK waits (None: `RETRY_FIRST_SECONDS`, read at use time).
    retry: SetSnapshot | None = None
    retry_at: float = 0.0
    retry_delay: float | None = None
    # The stream's handler task, and the status it is ending with once it ends (None while it runs).
    task: asyncio.Task[Any] | None = None
    closing: Close | None = None
    # The host's lanes (`interfaces.LaneHost`): their per-stream state, which the core never reads, the snapshot
    # that waits for them, and whether a ("lane", None) event is already queued.
    lane_state: Any = None
    deferred: SetSnapshot | None = None
    lane_poked: bool = False
    # What the lanes serve (`interfaces.LaneHost.declare`): the newest compatible snapshot this stream was offered, the
    # node's desired snapshot as last offered or retracted to, and the keys of those the host was last told about.
    lane_newest: SetSnapshot | None = None
    desired: SetSnapshot | None = None
    lanes_for: tuple[tuple[int, int, bytes], ...] = ()

    def poke_lane(self) -> None:
        """Asks the stream's loop for a turn: a host's lane has something to do. Coalesces."""
        if not self.lane_poked:
            self.lane_poked = True
            self.events.put_nowait(("lane", None))

    def reset_retry(self) -> None:
        """An ACK, a newer revision: no pending retry, and the next one waits the first delay again."""
        self.retry, self.retry_delay = None, None

    def retract(self, current: SetSnapshot | None) -> None:
        """A pass replaced or dropped the set's cached plan; `current` is this node's desired snapshot
        now. A pending retry of any other revision is cancelled: after a restore, the lost
        revision is never sent again. The same holds for a snapshot the stream has not written yet: an offer the
        loop has not taken, one that waits behind an unanswered snapshot, a deferred one (a revision a restore removed
        must not reach the node). An offer that is dropped is replaced by `current`, which the offers it had
        absorbed may have hidden. A newer `current` reaches the stream as an offer."""
        if self.offered is not None and (current is None or self.offered.key != current.key):
            self.offered = current
        if self.waiting is not None and (current is None or self.waiting.key != current.key):
            self.waiting = None
        if self.retry is not None and (current is None or self.retry.key != current.key):
            self.reset_retry()
        if self.deferred is not None and (current is None or self.deferred.key != current.key):
            self.deferred = None  # a snapshot that waited for a host's lane is not the node's desired one any more
        if (current.key if current is not None else None) != (self.desired.key if self.desired is not None else None):
            self.desired = current
            self.poke_lane()  # the loop tells the host's lanes in its next turn

    def schedule_retry(self, snapshot: SetSnapshot, now: float) -> None:
        delay = self.retry_delay if self.retry_delay is not None else RETRY_FIRST_SECONDS
        self.retry, self.retry_at = snapshot, now + delay
        self.retry_delay = min(delay * 2, RETRY_MAX_SECONDS)

    def is_desired(self, snapshot: SetSnapshot) -> bool:
        """`snapshot` is the node's desired snapshot now: every offer sets it, a retract changes or clears it."""
        return self.desired is not None and self.desired.key == snapshot.key

    def is_new(self, snapshot: SetSnapshot) -> bool:
        return self.newest is None or (snapshot.epoch, snapshot.generation) > self.newest

    def offer(self, snapshot: SetSnapshot) -> None:
        """Keeps the newest offer until the stream's loop takes it."""
        pending = self.offered
        if pending is None or (snapshot.epoch, snapshot.generation) > (pending.epoch, pending.generation):
            self.offered = snapshot
        if pending is None:
            self.events.put_nowait(("snapshot", None))

    def take_offer(self) -> SetSnapshot | None:
        offered, self.offered = self.offered, None
        return offered

    def close(self, code: grpc.StatusCode, details: str) -> None:
        self.events.put_nowait(("close", Close(code, details)))

    def supersede(self) -> None:
        """A newer stream of the node was accepted. The handler task is cancelled directly, not only
        sent a close event: a handler stuck in a write to a peer that stopped reading never reads its
        events (owner decision OD2). It still ends the RPC `ABORTED superseded`.
        A handler that is already ending is left to finish."""
        if self.closing is None:
            self.closing = Close(grpc.StatusCode.ABORTED, "superseded")
            if self.task is not None:
                self.task.cancel()

    def seconds_to_expiry(self) -> float:
        return (self.peer.not_after - datetime.now(UTC)).total_seconds()


class SessionRegistry:
    """Open streams by node id. A newer accepted stream for a node replaces the older one."""

    def __init__(self) -> None:
        self.by_node: dict[str, Session] = {}

    def add(self, session: Session) -> Session | None:
        older = self.by_node.get(session.node_id)
        self.by_node[session.node_id] = session
        return older

    def remove(self, session: Session) -> None:
        if self.by_node.get(session.node_id) is session:
            del self.by_node[session.node_id]

    def offer(self, view: SetView) -> None:
        """Each stream of the set gets its node's desired snapshot; a node with none gets nothing."""
        for session in list(self.by_node.values()):
            if session.set_id == view.set_id:
                desired = view.desired(session.node_id)
                if desired is not None:
                    session.offer(desired)

    def retract(self, set_id: UUID, current: SetView | None) -> None:
        for session in list(self.by_node.values()):
            if session.set_id == set_id:
                session.retract(current.desired(session.node_id) if current is not None else None)

    def close_all(self, code: grpc.StatusCode, details: str) -> None:
        for session in list(self.by_node.values()):
            session.close(code, details)
