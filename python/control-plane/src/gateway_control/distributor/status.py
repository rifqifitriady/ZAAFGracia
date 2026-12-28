"""`node_status` writes (C2 spec §7.4): on accept, on send, on ApplyResult, on close, and one
`last_seen_at` statement for every open stream every 30 s. C3 (§9): accept writes only while the
node is still registered to the stream's set (review L1) and resets the compatibility (review N-6).

`SEEN_FLUSH_SECONDS` is read at use time, so tests can shorten it.

`StatusWriter` is the control plane's `StatusSink` (`gateway_distributor.interfaces`). `after` is called
with the session after an accepted stream, after an ApplyResult is written and after a stream is
closed: the rollout monitor's wake-up (`Distributor.poke_if_cohort`), which the core knows nothing of."""

from __future__ import annotations

from collections.abc import Callable

import psycopg

from gateway_control.distributor.plan_cache import SetSnapshot
from gateway_control.problems import storable_text
from gateway_control.store import node_status as status_store
from gateway_control.store.pool import Database

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.sessions import Session, revision_of

SEEN_FLUSH_SECONDS = 30.0
MAX_ERRORS = 200


def errors_of(result: pb.ApplyResult) -> list[dict[str, str]]:
    """The NACK errors as stored in `node_status.last_errors`: at most `MAX_ERRORS`, each field cut
    to the spec's length, characters PostgreSQL cannot store (NUL, other controls) replaced."""
    return [
        {"code": storable_text(e.code[:64]), "pointer": storable_text(e.pointer[:512]), "message": storable_text(e.message[:512])}
        for e in list(result.errors)[:MAX_ERRORS]
    ]


def _nothing(session: Session) -> None:
    return None


class StatusWriter:
    def __init__(self, db: Database, after: Callable[[Session], None] = _nothing) -> None:
        self.db = db
        self.after = after

    async def accepted(self, session: Session) -> bool:
        """False when the node is no longer registered to the stream's set: deleted, or moved to
        another set, meanwhile. Records the row's `connected_at` on the session, so `closed` never
        marks a newer stream disconnected."""
        hello = session.hello
        try:
            async with self.db.connection() as conn, conn.transaction():
                connected_at = await status_store.accepted(
                    conn,
                    session.node_id,
                    session.set_id,
                    runtime_version=storable_text(hello.runtime_version[:64]),
                    capabilities=[storable_text(name[:64]) for name in list(hello.capabilities)[:64]],
                    payload_formats=[storable_text(name[:128]) for name in list(hello.supported_payload_formats)[:16]],
                    cert_serial=session.peer.serial,
                    cert_not_after=session.peer.not_after,
                    reported=revision_of(hello.active_revision if hello.HasField("active_revision") else None, session.set_id),
                )
        except psycopg.errors.ForeignKeyViolation:
            return False
        if connected_at is None:
            return False
        session.connected_at = connected_at
        self.after(session)
        return True

    async def sent(self, session: Session, snapshot: SetSnapshot) -> None:
        async with self.db.connection() as conn, conn.transaction():
            await status_store.sent(conn, session.node_id, snapshot.epoch, snapshot.generation)

    async def compatibility(self, session: Session, missing: list[str]) -> None:
        async with self.db.connection() as conn, conn.transaction():
            await status_store.compatibility(conn, session.node_id, missing)

    async def held(self, session: Session, reason: str | None) -> None:
        async with self.db.connection() as conn, conn.transaction():
            await status_store.held(conn, session.node_id, reason)

    async def result(self, session: Session, snapshot: SetSnapshot, result: pb.ApplyResult) -> None:
        active = revision_of(result.active_revision if result.HasField("active_revision") else None, session.set_id)
        ack = result.status == pb.APPLY_STATUS_ACK
        async with self.db.connection() as conn, conn.transaction():
            await status_store.result(
                conn,
                session.node_id,
                ack=ack,
                epoch=snapshot.epoch,
                generation=snapshot.generation,
                errors=[] if ack else errors_of(result),
                active=active,
            )
        self.after(session)

    async def closed(self, session: Session) -> None:
        if session.connected_at is None:
            return  # never accepted: there is no row of this stream
        try:
            async with self.db.connection() as conn, conn.transaction():
                await status_store.closed(conn, session.node_id, session.connected_at)
        finally:
            self.after(session)

    async def flush_seen(self, sessions: list[Session]) -> None:
        seen = [s for s in sessions if s.seen]
        if not seen:
            return
        # Cleared before the write, so a message received while it runs marks the session again;
        # restored when the write fails, so the next flush still writes them.
        for session in seen:
            session.seen = False
        try:
            async with self.db.connection() as conn, conn.transaction():
                await status_store.seen(conn, [s.node_id for s in seen])
        except BaseException:
            for session in seen:
                session.seen = True
            raise
