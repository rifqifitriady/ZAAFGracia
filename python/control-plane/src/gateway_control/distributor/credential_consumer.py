"""The distributor side of the credential channel (spec 10.2): which message each stream is owed, built from
the database, and what each node answered.

`CredentialConsumer` is the control plane's `LaneHost` (`gateway_distributor.interfaces`): the core calls it at fixed
points of every stream's loop. Per stream it keeps a `Lanes` in `Session.lane_state`, built when the stream opens from
the node's Hello. It keeps the newest generation of every key set that has an open stream (`heads`, read every 5 s and
on `NOTIFY gateway_control_credentials`), the newest loaded state of each (`KeySetState`, no key in it) and the
distributor-wide gate for full sets. The rules of what to send are `credential_lane.py`'s.
Nothing here is on the request path of a gateway."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import UUID

import psycopg

from gateway_control.credential_sets import KeySetState, SetTooLarge, delta_message, full_message, load_state
from gateway_control.distributor.credential_lane import FullGate, Head, Lane, Lanes, Outcome
from gateway_control.logs import log
from gateway_control.secret_keys import FileKeyWrap, KeyWrapError
from gateway_control.store import credentials as store
from gateway_control.store.pool import Database

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.sessions import Session, SessionRegistry
from gateway_distributor.snapshot import SetSnapshot

POLL_SECONDS = 5.0
STATE_MAX_AGE_SECONDS = 3_600.0  # a loaded state is reused for the generation it was built for, and no longer than this
MAX_KEY_SETS_PER_STREAM = 16  # the cap on declared key sets (spec 5.2)
MAX_REPORTED_KEY_SETS = 64  # what a Hello is read for: a node holds at most the declared ones
CAPABILITY_CLIENT_CERT_SETS = "client_cert_sets"  # what a node reports to be sent a key set of kind client_cert
CLOSE_NACK = "credential_nack"
CLOSE_TIMEOUT = "credential_apply_timeout"


@dataclass
class Prepared:
    """One message for a stream, built but not yet written."""

    lane: Lane
    kind: str  # full, delta or beacon
    epoch: int
    generation: int
    message: pb.ControlMessage
    ticket: tuple[tuple[str, int], str] | None = None


def lanes_of(session: Session) -> Lanes:
    state = session.lane_state
    assert isinstance(state, Lanes)
    return state


class CredentialConsumer:
    def __init__(
        self, db: Database, key_wrap: FileKeyWrap | None, sessions: SessionRegistry,
        *, clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
    ) -> None:
        self.db, self.key_wrap, self.sessions = db, key_wrap, sessions
        self.clock, self.wall = clock, wall
        self.gate = FullGate()
        self.heads: dict[tuple[UUID, str], Head] = {}
        self.kinds: dict[tuple[UUID, str], str] = {}  # the kind of each key set in `heads`
        self._states: dict[tuple[UUID, str], tuple[KeySetState, float]] = {}
        self._locks: dict[tuple[UUID, str], asyncio.Lock] = {}
        self._moved: dict[tuple[UUID, str], float] = {}  # when a state load last moved a head forward (after the load)
        self._wake = asyncio.Event()
        self._refreshing = asyncio.Lock()
        self._streams = itertools.count(1)

    # ---- the lane host the core calls -------------------------------------------------------------------------------

    def open(self, session: Session) -> None:
        hello = session.hello
        session.lane_state = Lanes(
            "credential_sets" in hello.capabilities,
            reported={s.key_set_id: (s.epoch, s.generation) for s in list(hello.credential_state)[:MAX_REPORTED_KEY_SETS] if s.key_set_id},
            stream=next(self._streams),
        )

    def close(self, session: Session) -> None:
        if isinstance(session.lane_state, Lanes):
            self.gate.release_all(self._owner(session))  # this stream's places only: a newer stream of the node keeps its own

    @staticmethod
    def _owner(session: Session) -> tuple[str, int]:
        return (session.node_id, lanes_of(session).stream)

    async def declare(self, session: Session, snapshots: Sequence[SetSnapshot]) -> None:
        """The key sets this stream is sent: those its newest snapshot or its node's desired one declares (spec 5.2 step
        7). A key set whose generation is not known yet is read first, so the generation a snapshot waits for is not a
        stale one.

        A key set of kind `client_cert` is declared only for a node that reports `client_cert_sets`: a node without it
        is not sent the set, and nothing is recorded for it (the revision that needs the set is kept from that node by
        its capabilities; the node's own refusal of the kind stays the second guard)."""
        lanes = lanes_of(session)
        needs = {key_set for snapshot in snapshots for key_set in snapshot.needs}
        if lanes.enabled and any(self.head(session.set_id, ks) is None for ks in needs):
            await self.refresh()
        if CAPABILITY_CLIENT_CERT_SETS not in session.hello.capabilities:
            needs = {ks for ks in needs if self.kinds.get((session.set_id, ks)) != store.KIND_CLIENT_CERT}
        for key_set in lanes.declare(needs, {ks: self.head(session.set_id, ks) for ks in needs}):
            self.gate.release((self._owner(session), key_set))  # a place in the queue for a key set no longer declared
        if lanes.lanes:
            session.poke_lane()  # the loop takes a turn at once: a lane that is owed a set does not wait for its timer

    async def hold_reason(self, session: Session, snapshot: SetSnapshot) -> str | None:
        """A snapshot that declares key sets waits until each is acknowledged on this stream, and while this
        distributor cannot open their verifier keys (spec 5.2 step 6)."""
        if not snapshot.needs:
            return None
        if self.key_wrap is None and self._needs_key_wrap(session, snapshot.needs):
            return "secret_provider_missing"
        return None if lanes_of(session).ready(set(snapshot.needs)) else "credentials_pending"

    def releasable(self, session: Session, snapshot: SetSnapshot) -> bool:
        if self.key_wrap is None and self._needs_key_wrap(session, snapshot.needs):
            return False
        return lanes_of(session).ready(set(snapshot.needs))

    def _needs_key_wrap(self, session: Session, key_sets: Sequence[str]) -> bool:
        """Only a key set of kind `api_key` is sent verifier keys that must be opened; a `client_cert` set holds no
        secret. A key set whose kind is not known is taken to need it."""
        return any(self.kinds.get((session.set_id, ks)) != store.KIND_CLIENT_CERT for ks in key_sets)

    async def pump(
        self, session: Session, write: Callable[[pb.ControlMessage], Awaitable[None]], now: float, *, after_snapshot: bool
    ) -> None:
        """Writes the credential messages this stream is owed: deltas and beacons before its snapshot, full sets after.
        A lane gets one message at a time (spec 5.2 step 1)."""
        for _ in range(MAX_KEY_SETS_PER_STREAM):
            prepared = await self.prepare(session, now, full=after_snapshot)
            if prepared is None:
                return
            try:
                await write(prepared.message)
            except BaseException:
                self.abandon(prepared)
                raise
            self.sent(prepared, now)

    def wake_at(self, session: Session, now: float) -> float | None:
        lanes = lanes_of(session)
        due = lanes.next_due(now, self.heads_of(session))
        deadline = lanes.deadline()
        times = [t for t in (due, deadline) if t is not None]
        return min(times) if times else None

    def expired(self, session: Session, now: float) -> str | None:
        return CLOSE_TIMEOUT if lanes_of(session).expired(now) else None

    async def on_message(self, session: Session, message: pb.NodeMessage, now: float) -> str | None:
        if not message.HasField("credential_result"):
            return None
        outcome = await self.on_result(session, message.credential_result, now)
        return CLOSE_NACK if outcome.kind == "close" else None

    # ---- heads ----------------------------------------------------------------------------------------------------

    def wake(self) -> None:
        self._wake.set()

    def head(self, set_id: UUID, key_set: str) -> Head | None:
        return self.heads.get((set_id, key_set))

    def heads_of(self, session: Session) -> dict[str, Head | None]:
        return {ks: self.head(session.set_id, ks) for ks in lanes_of(session).lanes}

    async def refresh(self) -> None:
        """Reads the generation of every key set of a set that has a stream. A failure leaves the old heads, whose
        `checked_at` then ages: no beacon is sent on it. A head is stamped with the time its read began, so a beacon
        never claims more freshness than the read had."""
        async with self._refreshing:
            set_ids = sorted({s.set_id for s in self.sessions.by_node.values()}, key=str)
            if not set_ids:
                self.heads.clear()
                self.kinds.clear()
                self._states.clear()
                self._locks.clear()
                self._moved.clear()
                return
            started = self.clock()
            async with self.db.connection() as conn, conn.transaction():
                cursor = await conn.execute(
                    """SELECT k.set_id, k.id, k.kind, k.generation, e.epoch FROM key_sets k JOIN set_epochs e ON e.set_id = k.set_id
                       WHERE k.set_id = ANY(%s) AND k.deleted_at IS NULL""",
                    (set_ids,),
                )
                rows = await cursor.fetchall()
            seen = set()
            changed: list[tuple[UUID, str, int]] = []
            for row in rows:
                key = (row["set_id"], row["id"])
                seen.add(key)
                self.kinds[key] = row["kind"]
                old = self.heads.get(key)
                new = Head(int(row["epoch"]), int(row["generation"]), started)
                moved = self._moved.get(key)
                if old is not None and moved is not None and moved >= started and (old.epoch, old.generation) > (new.epoch, new.generation):
                    continue  # a state loaded while this read ran already saw a newer generation: never step back from it
                self.heads[key] = new
                if old is None or (old.epoch, old.generation) != (new.epoch, new.generation):
                    self._poke_set(row["set_id"], row["id"])
                    changed.append((row["set_id"], row["id"], new.generation))
            for key in [k for k in self.heads if k not in seen]:
                del self.heads[key]
                self.kinds.pop(key, None)
                self._moved.pop(key, None)
            for key in [k for k in self._states if k not in self.heads]:
                del self._states[key]
                self._locks.pop(key, None)
            await self._prune(changed)

    async def _prune(self, changed: list[tuple[UUID, str, int]]) -> None:
        """The periodic pruning of the changelog (spec 10.2): a key set whose generation moved keeps its last
        `store.CHANGE_WINDOW` generations of changes. A delta reaches back at most `WINDOW_GENERATIONS` (500), so
        what goes is never needed. A failure is logged and retried with the key set's next change."""
        due = [(set_id, key_set, generation) for set_id, key_set, generation in changed if generation > store.CHANGE_WINDOW + 1]
        if not due:
            return
        try:
            async with self.db.connection() as conn, conn.transaction():
                for set_id, key_set, generation in due:
                    await store.prune_changes(conn, set_id, key_set, generation)
        except psycopg.Error as error:
            log("credential_prune_failed", level="warn", reason=type(error).__name__)

    def _poke_set(self, set_id: UUID, key_set: str) -> None:
        for session in list(self.sessions.by_node.values()):
            if session.set_id == set_id and isinstance(session.lane_state, Lanes) and key_set in session.lane_state.lanes:
                session.poke_lane()

    async def run(self, stop: asyncio.Event) -> None:
        """Reads the heads every `POLL_SECONDS` and at once on a notification, until `stop` is set."""
        while not stop.is_set():
            self._wake.clear()  # before the read: a change committed while it runs is read again at once
            try:
                await self.refresh()
            except Exception as error:  # noqa: BLE001 - the next pass reads again; the beacon stops meanwhile
                log("credential_refresh_failed", level="warn", reason=type(error).__name__)
            waits = [asyncio.ensure_future(self._wake.wait()), asyncio.ensure_future(stop.wait())]
            try:
                await asyncio.wait(waits, timeout=POLL_SECONDS, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()
                await asyncio.gather(*waits, return_exceptions=True)

    # ---- building ---------------------------------------------------------------------------------------------------

    async def _state(self, set_id: UUID, key_set: str, head: Head) -> KeySetState | None:
        """The state of the key set at the generation of `head`, loaded once and shared by every stream that needs it. The
        database is read again for any other generation, so a restore never reuses a newer state."""
        key = (set_id, key_set)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._states.get(key)
            now = self.clock()  # before the read: what the load sees is at least this old
            if cached is not None and (cached[0].epoch, cached[0].generation) == (head.epoch, head.generation) and now - cached[1] < STATE_MAX_AGE_SECONDS:
                return cached[0]
            async with self.db.connection() as conn:
                state = await load_state(conn, self.key_wrap, set_id, key_set, int(self.wall()))
            if state is not None:
                self._states[key] = (state, now)
                current = self.heads.get(key)  # not `head`: a read of the heads may have moved it while the load ran
                if current is not None and (state.epoch, state.generation) > (current.epoch, current.generation):
                    # A change committed after the heads were read: the database was just consulted, so this is its head,
                    # stamped with the time the read began (a beacon never claims more freshness than the read had).
                    # A head already newer than the load is kept: the load never moves it back.
                    self.heads[key] = Head(state.epoch, state.generation, now)
                    self._moved[key] = self.clock()  # a read of the heads that began before this may not have seen it
                    self._poke_set(set_id, key_set)
            return state

    def _block(self, session: Session, lane: Lane, head: Head, reason: str) -> None:
        """Nothing more is sent for this generation of the key set on this stream; a newer one is tried."""
        lane.blocked = (head.epoch, head.generation)
        lane.last_error = reason
        log(
            "credential_set_unsendable", level="error", node_id=session.node_id, set_id=session.set_id, key_set=lane.key_set,
            generation=head.generation, reason=reason,
        )

    async def prepare(self, session: Session, now: float, *, full: bool) -> Prepared | None:
        """The next message a lane of this stream is owed, or None. `full` selects the full sets, which go after the
        snapshot on the stream; deltas and beacons go before it. One message per call: the loop calls again."""
        lanes = lanes_of(session)
        if not lanes.enabled:
            return None
        for lane in lanes.lanes.values():
            if self.key_wrap is None and self.kinds.get((session.set_id, lane.key_set)) != store.KIND_CLIENT_CERT:
                continue  # a key set of verifier keys is not sent without the means to open them
            head = self.head(session.set_id, lane.key_set)
            action = lane.plan(now, head)
            ticket = (self._owner(session), lane.key_set)
            if action != "full":
                self.gate.withdraw(ticket)  # a lane that waited in line and no longer asks for a full set leaves it
            if action is None or head is None or (action == "full") != full:
                continue
            if action == "beacon":
                return Prepared(lane, "beacon", head.epoch, head.generation, pb.ControlMessage(
                    credential_status=pb.CredentialSetStatus(key_set_id=lane.key_set, epoch=head.epoch, generation=head.generation)))
            try:
                state = await self._state(session.set_id, lane.key_set, head)
                if state is None:
                    self.gate.withdraw(ticket)  # the key set is gone
                    continue
                if action == "delta" and lane.held is not None:
                    delta = await self._delta(session, lane, state)
                    if delta is not None:
                        return Prepared(lane, "delta", delta.epoch, delta.generation, pb.ControlMessage(credential_delta=delta))
                    # Too big, not contiguous or another epoch: a full set, which goes after the snapshot.
                    lane.resync = (head.epoch, head.generation)
                    continue
                if not self.gate.acquire(ticket):
                    continue
                try:
                    message = full_message(state, self.key_wrap, session.set_id)
                except BaseException as error:
                    self.gate.release(ticket)
                    if isinstance(error, SetTooLarge):
                        self._block(session, lane, head, "CREDENTIAL_SET_TOO_LARGE")
                        continue
                    raise
                return Prepared(lane, "full", message.epoch, message.generation, pb.ControlMessage(credential_set=message), ticket)
            except KeyWrapError:
                self.gate.withdraw(ticket)
                self._block(session, lane, head, "KEY_UNAVAILABLE")  # a verifier key does not open: never sent without it
        return None

    async def _delta(self, session: Session, lane: Lane, state: KeySetState) -> pb.CredentialDelta | None:
        assert lane.held is not None
        if lane.held[0] != state.epoch:
            return None
        async with self.db.connection() as conn, conn.transaction():
            changes = await store.changes_between(conn, session.set_id, lane.key_set, lane.held[1], state.generation)
        contiguous = sorted({generation for generation, _, _ in changes}) == list(range(lane.held[1] + 1, state.generation + 1))
        return delta_message(state, lane.held[1], changes, self.key_wrap, session.set_id) if contiguous else None

    def sent(self, prepared: Prepared, now: float) -> None:
        prepared.lane.sent(prepared.kind, prepared.epoch, prepared.generation, now)
        if prepared.ticket is not None:
            self.gate.release(prepared.ticket)

    def abandon(self, prepared: Prepared) -> None:
        if prepared.ticket is not None:
            self.gate.release(prepared.ticket)

    # ---- answers ----------------------------------------------------------------------------------------------------

    async def on_result(self, session: Session, result: pb.CredentialApplyResult, now: float) -> Outcome:
        lane = lanes_of(session).lanes.get(result.key_set_id)
        if lane is None:
            log("credential_result_unexpected", level="warn", node_id=session.node_id, key_set=result.key_set_id[:64])
            return Outcome("unexpected")
        ack = result.status == pb.APPLY_STATUS_ACK
        codes = [e.code[:64] for e in result.errors]
        outcome = lane.on_result(result.epoch, result.generation, ack, codes, now)
        if outcome.kind == "unexpected":
            log("credential_result_unexpected", level="warn", node_id=session.node_id, key_set=lane.key_set, generation=result.generation)
            return outcome
        try:
            async with self.db.connection() as conn, conn.transaction():
                await store.record_node_result(
                    conn, session.set_id, session.node_id, lane.key_set, result.epoch, result.generation,
                    "ack" if ack else "nack", None if ack else (codes[0] if codes else "UNKNOWN"),
                )
        except psycopg.errors.ForeignKeyViolation:
            # The node was removed or moved, or the key set deleted, while the stream was open: the registration re-check
            # ends the stream, and there is no row to write for it.
            log("credential_result_unrecorded", level="warn", node_id=session.node_id, key_set=lane.key_set)
        log("credential_result", level="info" if ack else "warn", node_id=session.node_id, key_set=lane.key_set,
            generation=result.generation, error_codes=sorted(set(codes))[:20])
        return outcome
