"""The control plane's lane host against PostgreSQL, driven without a stream: what each stream is owed, in which pass, and what
an answer changes. Time is a list the tests move; nothing sleeps. The stream loop itself (the core calls these methods) is tested
in the core's `test_lanes.py` and end to end with a real node."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from conftest import insert_set, register_node, rows
from test_credential_sets import KEK, KEY_SET, WRAP, Node, connect

from gateway_control import api_keys
from gateway_control.distributor import credential_consumer as consumer_module
from gateway_control.distributor import credential_lane as lane_module
from gateway_control.distributor.credential_consumer import CredentialConsumer
from gateway_control.secret_keys import FileKeyWrap
from gateway_control.store import credentials as store
from gateway_control.store.pool import Database

from gateway_distributor.identity import PeerIdentity
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.sessions import Session, SessionRegistry
from gateway_distributor.snapshot import SetSnapshot
from gateway_distributor.testing import snapshot_of

PEER = PeerIdentity(node_id="edge-1", serial="ab", not_after=datetime(2100, 1, 1, tzinfo=UTC))


class World:
    """One database pool, one consumer and a clock the test moves."""

    def __init__(self, dsn: str, key_wrap: FileKeyWrap | None = WRAP) -> None:
        self.dsn = dsn
        self.db = Database(dsn, min_size=1, max_size=4)
        self.now = [1_000.0]
        self.sessions = SessionRegistry()
        self.consumer = CredentialConsumer(self.db, key_wrap, self.sessions, clock=lambda: self.now[0])
        self.written: dict[str, list[pb.ControlMessage]] = {}

    def session(self, node_id: str, set_id: UUID, *, capabilities: tuple[str, ...] = ("routing", "credential_sets"), reported: tuple[tuple[str, int, int], ...] = ()) -> Session:
        hello = pb.Hello(
            node_id=node_id, capabilities=list(capabilities),
            credential_state=[pb.CredentialState(key_set_id=k, epoch=e, generation=g) for k, e, g in reported],
        )
        session = Session(node_id, set_id, dataclasses.replace(PEER, node_id=node_id), hello, "test")
        self.sessions.add(session)
        self.consumer.open(session)
        return session

    async def pump(self, session: Session, *, after_snapshot: bool) -> list[pb.ControlMessage]:
        sent: list[pb.ControlMessage] = []

        async def write(message: pb.ControlMessage) -> None:
            sent.append(message)

        await self.consumer.pump(session, write, self.now[0], after_snapshot=after_snapshot)
        self.written.setdefault(session.node_id, []).extend(sent)
        return sent

    async def declare(self, session: Session, generation: int = 1, needs: tuple[str, ...] = (KEY_SET,)) -> SetSnapshot:
        snapshot = dataclasses.replace(snapshot_of(session.set_id, generation), needs=needs)
        await self.consumer.declare(session, [snapshot])
        return snapshot

    async def answer(self, session: Session, message: pb.ControlMessage, *, ack: bool = True, code: str = "") -> str | None:
        payload = message.WhichOneof("payload")
        body = message.credential_set if payload == "credential_set" else message.credential_delta
        result = pb.CredentialApplyResult(
            node_id=session.node_id, key_set_id=body.key_set_id, epoch=body.epoch, generation=body.generation,
            status=pb.APPLY_STATUS_ACK if ack else pb.APPLY_STATUS_NACK, errors=[] if ack else [pb.ApplyError(code=code)],
        )
        return await self.consumer.on_message(session, pb.NodeMessage(credential_result=result), self.now[0])


def run(dsn: str, scenario: Callable[[World], Awaitable[None]], *, key_wrap: FileKeyWrap | None = WRAP) -> None:
    async def main() -> None:
        world = World(dsn, key_wrap)
        await world.db.open()
        try:
            await scenario(world)
        finally:
            await world.db.close()

    asyncio.run(main())


async def seed(dsn: str, set_id: UUID, *, key: int = 1, consumers: int = 2) -> bytes:
    """A key set with consumers and one credential; returns its lookup id."""
    conn = await connect(dsn)
    try:
        async with conn.transaction():
            await store.create_key_set(conn, set_id, KEY_SET, 366, "test")
            await store.add_verifier_key(conn, set_id, KEY_SET, 1, WRAP.seal(bytes([key]) * 32, aad=api_keys.verifier_key_aad(set_id, KEY_SET, 1)))
            ops = []
            for n in range(consumers):
                await store.create_consumer(conn, set_id, KEY_SET, f"c{n}", f"tenant-{key}", None, [f"scope-{key}"], [], "test")
                ops.append(("upsert_consumer", f"c{n}"))
            new = api_keys.generate()
            await store.insert_credential(conn, set_id, KEY_SET, new.lookup_id, "c0", 1, api_keys.mac(bytes([key]) * 32, new.lookup_id, new.secret), None, "test", datetime.now(UTC) + timedelta(days=5))
            ops.append(("upsert_credential", api_keys.lookup_text(new.lookup_id)))
            await store.commit_change(conn, set_id, KEY_SET, ops)
        return new.lookup_id
    finally:
        await conn.close()


def generation_of(dsn: str, set_id: UUID) -> int:
    [(generation,)] = rows(dsn, "SELECT generation FROM key_sets WHERE set_id = %s AND id = %s", (str(set_id), KEY_SET))
    return int(generation)


async def change(dsn: str, set_id: UUID, lookup_id: bytes) -> None:
    conn = await connect(dsn)
    try:
        async with conn.transaction():
            await conn.execute("SELECT 1 FROM key_sets WHERE set_id = %s AND id = %s FOR UPDATE", (set_id, KEY_SET))
            await store.revoke_credential(conn, set_id, KEY_SET, lookup_id, "test")
            await store.commit_change(conn, set_id, KEY_SET, [("revoke", api_keys.lookup_text(lookup_id))])
    finally:
        await conn.close()


def test_a_node_holding_nothing_waits_for_a_full_set_that_goes_after_its_snapshot(database: str) -> None:
    set_id = UUID(insert_set(database, "first"))
    register_node(database, "edge-1", str(set_id))

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        session = w.session("edge-1", set_id)
        snapshot = await w.declare(session)
        assert await w.consumer.hold_reason(session, snapshot) == "credentials_pending"
        assert not w.consumer.releasable(session, snapshot)
        assert await w.pump(session, after_snapshot=False) == []  # a full set is never written before the snapshot's turn
        [message] = await w.pump(session, after_snapshot=True)
        assert message.WhichOneof("payload") == "credential_set"
        assert await w.pump(session, after_snapshot=True) == []  # one unacknowledged message per key set
        node = Node()
        node.apply_full(message.credential_set)
        state = await w.consumer._state(set_id, KEY_SET, w.consumer.head(set_id, KEY_SET))  # type: ignore[arg-type]
        assert state is not None and node.digest() == state.digest
        assert await w.consumer.hold_reason(session, snapshot) == "credentials_pending"  # not acknowledged yet
        assert await w.answer(session, message) is None
        assert await w.consumer.hold_reason(session, snapshot) is None and w.consumer.releasable(session, snapshot)
        assert w.consumer.gate.holding == set()  # the place at the gate is given back once the set is written
        [(result, generation)] = rows(database, "SELECT result, generation FROM node_credential_status WHERE node_id = 'edge-1'")
        assert (result, generation) == ("ack", state.generation)

    run(database, scenario)


def test_a_current_node_gets_a_beacon_only_while_the_database_was_read_within_ten_seconds(database: str) -> None:
    set_id = UUID(insert_set(database, "beacon"))
    register_node(database, "edge-1", str(set_id))

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        session = w.session("edge-1", set_id)
        await w.declare(session)
        [full] = await w.pump(session, after_snapshot=True)
        await w.answer(session, full)
        w.now[0] += 0.4
        assert await w.pump(session, after_snapshot=False) == []  # writes of one lane are 500 ms apart
        w.now[0] += 0.2
        [first] = await w.pump(session, after_snapshot=False)  # the database was read 0.6 s ago: the node is told it is current
        generation = w.consumer.head(set_id, KEY_SET).generation  # type: ignore[union-attr]
        assert (first.credential_status.key_set_id, first.credential_status.epoch, first.credential_status.generation) == (KEY_SET, 1, generation)
        w.now[0] += 5.0
        await w.consumer.refresh()
        assert await w.pump(session, after_snapshot=False) == []  # a beacon is sent every ten seconds, not on every turn
        w.now[0] += 5.1
        [second] = await w.pump(session, after_snapshot=False)  # due, and the database was read 5.1 s ago
        assert second.WhichOneof("payload") == "credential_status"
        w.now[0] += 10.5
        assert await w.pump(session, after_snapshot=False) == []  # due, but the last read of the database is 15.6 s old
        await w.consumer.refresh()
        [beacon] = await w.pump(session, after_snapshot=False)
        assert beacon.WhichOneof("payload") == "credential_status" and beacon.credential_status.generation == generation

    run(database, scenario)


def test_a_revocation_reaches_a_current_node_as_one_delta_after_the_spacing(database: str) -> None:
    set_id = UUID(insert_set(database, "revoke"))
    register_node(database, "edge-1", str(set_id))

    async def scenario(w: World) -> None:
        lookup = await seed(database, set_id)
        session = w.session("edge-1", set_id)
        snapshot = await w.declare(session)
        [full] = await w.pump(session, after_snapshot=True)
        await w.answer(session, full)
        node = Node()
        node.apply_full(full.credential_set)
        assert lookup in node.credentials
        await change(database, set_id, lookup)
        await w.consumer.refresh()
        # The stream holds the key set: a later snapshot that declares it is not held for the newer generation (spec 5.2 step 6).
        assert await w.consumer.hold_reason(session, await w.declare(session, 2)) is None
        assert snapshot.needs == (KEY_SET,)
        assert await w.pump(session, after_snapshot=False) == []  # the full set was written 0 s ago: 500 ms apart
        w.now[0] += 0.6
        [delta] = await w.pump(session, after_snapshot=False)
        assert delta.WhichOneof("payload") == "credential_delta"
        node.apply_delta(delta.credential_delta)
        assert lookup not in node.credentials and lookup in node.tombstones
        state = await w.consumer._state(set_id, KEY_SET, w.consumer.head(set_id, KEY_SET))  # type: ignore[arg-type]
        assert state is not None and node.digest() == state.digest
        assert await w.answer(session, delta) is None
        assert w.consumer.releasable(session, await w.declare(session, 2, needs=()))

    run(database, scenario)


def test_the_periodic_read_prunes_the_changelog_to_its_window(database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec 10.2: the changelog keeps the last `CHANGE_WINDOW` generations of a key set; a periodic job prunes the rest."""
    monkeypatch.setattr(store, "CHANGE_WINDOW", 3)
    set_id = UUID(insert_set(database, "prune"))
    register_node(database, "edge-1", str(set_id))

    async def touch() -> None:
        conn = await connect(database)
        try:
            async with conn.transaction():
                await conn.execute("SELECT 1 FROM key_sets WHERE set_id = %s AND id = %s FOR UPDATE", (set_id, KEY_SET))
                await store.commit_change(conn, set_id, KEY_SET, [("upsert_consumer", "c0")])
        finally:
            await conn.close()

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        w.session("edge-1", set_id)
        await w.consumer.refresh()
        assert [g for (g,) in rows(database, "SELECT DISTINCT generation FROM credential_changes ORDER BY 1")] == [2], "nothing past the window yet"
        async def no_prune(*_: Any) -> int:
            return 0

        with monkeypatch.context() as unpruned:  # the commit prunes too: switch that off so the periodic read is what is under test
            unpruned.setattr(store, "prune_changes", no_prune)
            for _ in range(6):
                await touch()
        assert [g for (g,) in rows(database, "SELECT DISTINCT generation FROM credential_changes ORDER BY 1")] == [2, 3, 4, 5, 6, 7, 8]
        await w.consumer.refresh()
        assert generation_of(database, set_id) == 8
        assert [g for (g,) in rows(database, "SELECT DISTINCT generation FROM credential_changes ORDER BY 1")] == [6, 7, 8]
        await w.consumer.refresh()  # an unchanged head prunes nothing more
        assert [g for (g,) in rows(database, "SELECT DISTINCT generation FROM credential_changes ORDER BY 1")] == [6, 7, 8]

    run(database, scenario)


def test_a_committed_change_keeps_the_changelog_within_its_window_with_no_node_connected(database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bound holds from the commit itself: no distributor runs here, so nothing but `commit_change` can prune."""
    monkeypatch.setattr(store, "CHANGE_WINDOW", 3)
    set_id = UUID(insert_set(database, "bound"))

    async def scenario() -> None:
        await seed(database, set_id)
        for _ in range(6):
            conn = await connect(database)
            try:
                async with conn.transaction():
                    await conn.execute("SELECT 1 FROM key_sets WHERE set_id = %s AND id = %s FOR UPDATE", (set_id, KEY_SET))
                    await store.commit_change(conn, set_id, KEY_SET, [("upsert_consumer", "c0")])
            finally:
                await conn.close()
        assert generation_of(database, set_id) == 8
        assert [g for (g,) in rows(database, "SELECT DISTINCT generation FROM credential_changes ORDER BY 1")] == [6, 7, 8]
        conn = await connect(database)
        try:
            assert [g for g, _, _ in await store.changes_between(conn, set_id, KEY_SET, 5, 8)] == [6, 7, 8], "a delta inside the window still resolves"
        finally:
            await conn.close()

    asyncio.run(scenario())


def test_a_key_set_of_another_deployment_set_or_one_not_declared_is_never_sent(database: str) -> None:
    mine, other = UUID(insert_set(database, "mine")), UUID(insert_set(database, "other"))

    async def scenario(w: World) -> None:
        await seed(database, mine, key=1)
        await seed(database, other, key=9)
        conn = await connect(database)
        try:  # a second key set of my own set that no snapshot declares
            async with conn.transaction():
                await store.create_key_set(conn, mine, "internal", 366, "test")
        finally:
            await conn.close()
        session = w.session("edge-1", mine)
        await w.declare(session)
        [message] = await w.pump(session, after_snapshot=True)
        full = message.credential_set
        assert full.key_set_id == KEY_SET
        assert [c.tenant for c in full.consumers] == ["tenant-1", "tenant-1"]
        assert [bytes(k.key) for k in full.verifier_keys] == [bytes([1]) * 32]  # not the 9s of the other set
        assert await w.pump(session, after_snapshot=True) == []
        assert set(session.lane_state.lanes) == {KEY_SET}

    run(database, scenario)


def test_a_distributor_without_a_key_encryption_key_holds_the_snapshot_and_sends_nothing(database: str) -> None:
    set_id = UUID(insert_set(database, "nokek"))

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        session = w.session("edge-1", set_id)
        snapshot = await w.declare(session)
        assert await w.consumer.hold_reason(session, snapshot) == "secret_provider_missing"
        assert not w.consumer.releasable(session, snapshot)
        assert await w.pump(session, after_snapshot=True) == [] and await w.pump(session, after_snapshot=False) == []
        plain = await w.declare(session, 2, needs=())
        assert await w.consumer.hold_reason(session, plain) is None  # a snapshot that declares nothing is not held

    run(database, scenario, key_wrap=None)


def test_a_verifier_key_that_does_not_open_is_never_sent_and_leaves_the_snapshot_waiting(database: str) -> None:
    set_id = UUID(insert_set(database, "badkek"))

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        session = w.session("edge-1", set_id)
        snapshot = await w.declare(session)
        assert await w.pump(session, after_snapshot=True) == []
        assert session.lane_state.lanes[KEY_SET].last_error == "KEY_UNAVAILABLE"
        assert await w.consumer.hold_reason(session, snapshot) == "credentials_pending"
        assert w.consumer.gate.holding == set() and not w.consumer.gate.queue

    run(database, scenario, key_wrap=FileKeyWrap({"kek-test": bytes(reversed(KEK))}, "kek-test"))


def test_the_logs_of_the_lane_host_never_hold_a_verifier_key_a_mac_or_the_key_encryption_key(database: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Over a full set, a delta after a revocation and a verifier key that does not open, none of the secret material is written to the logs."""
    sent = UUID(insert_set(database, "logs-sent"))
    unopened = UUID(insert_set(database, "logs-unopened"))
    verifier = bytes([5]) * 32

    def spellings(raw: bytes) -> list[str]:
        standard, url = base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode()
        return [raw.hex(), api_keys.b32encode(raw), standard, standard.rstrip("="), url, url.rstrip("=")]

    async def normal(w: World) -> None:
        lookup = await seed(database, sent, key=5)
        session = w.session("edge-1", sent)
        await w.declare(session)
        [full] = await w.pump(session, after_snapshot=True)
        assert await w.answer(session, full) is None
        await change(database, sent, lookup)
        await w.consumer.refresh()
        w.now[0] += 1
        [delta] = await w.pump(session, after_snapshot=False)
        assert delta.WhichOneof("payload") == "credential_delta" and await w.answer(session, delta) is None

    async def not_opened(w: World) -> None:
        await seed(database, unopened, key=5)
        session = w.session("edge-2", unopened)
        await w.declare(session)
        assert await w.pump(session, after_snapshot=True) == []
        assert session.lane_state.lanes[KEY_SET].last_error == "KEY_UNAVAILABLE"

    capsys.readouterr()
    run(database, normal)
    run(database, not_opened, key_wrap=FileKeyWrap({"kek-test": bytes(reversed(KEK))}, "kek-test"))
    log = capsys.readouterr()
    macs = [bytes(m) for (m,) in rows(database, "SELECT mac FROM credentials")]
    assert len(macs) == 2
    canaries = [*spellings(verifier), *spellings(KEK), *spellings(bytes(reversed(KEK))), *[t for mac in macs for t in spellings(mac)]]
    assert '"event":"credential_set_unsendable"' in log.err, "the path with the key that does not open was taken"
    for canary in canaries:
        assert canary not in log.err and canary not in log.out, canary[:6]


def test_a_node_that_reports_a_set_of_another_epoch_or_from_the_future_gets_a_full_set_and_the_snapshot_waits(database: str) -> None:
    set_id = UUID(insert_set(database, "reported"))
    register_node(database, "edge-1", str(set_id))
    register_node(database, "edge-2", str(set_id))
    register_node(database, "edge-3", str(set_id))

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        now = generation_of(database, set_id)
        other_epoch = w.session("edge-1", set_id, reported=((KEY_SET, 7, now),))
        future = w.session("edge-2", set_id, reported=((KEY_SET, 1, now + 48),))
        current = w.session("edge-3", set_id, reported=((KEY_SET, 1, now),))
        for session in (other_epoch, future, current):
            snapshot = await w.declare(session)
            ready = w.consumer.releasable(session, snapshot)
            assert ready is (session is current), session.node_id  # what a node reports only counts when it can be this database's
            assert (await w.consumer.hold_reason(session, snapshot) is None) is ready
        for session in (other_epoch, future):
            [message] = await w.pump(session, after_snapshot=True)
            assert message.WhichOneof("payload") == "credential_set"
            await w.answer(session, message)
            assert w.consumer.releasable(session, await w.declare(session))

    run(database, scenario)


def test_the_nack_of_a_delta_is_answered_with_the_full_set_and_the_nack_of_a_full_set_ends_the_stream(database: str) -> None:
    set_id = UUID(insert_set(database, "nack"))
    register_node(database, "edge-1", str(set_id))

    async def scenario(w: World) -> None:
        lookup = await seed(database, set_id)
        session = w.session("edge-1", set_id)
        await w.declare(session)
        [full] = await w.pump(session, after_snapshot=True)
        await w.answer(session, full)
        await change(database, set_id, lookup)
        await w.consumer.refresh()
        w.now[0] += 1.0
        [delta] = await w.pump(session, after_snapshot=False)
        assert await w.answer(session, delta, ack=False, code="CREDENTIAL_BASE_MISMATCH") is None
        w.now[0] += 1.0
        assert await w.pump(session, after_snapshot=False) == []  # the full set goes after the snapshot
        [again] = await w.pump(session, after_snapshot=True)
        assert again.WhichOneof("payload") == "credential_set" and again.credential_set.generation == generation_of(database, set_id)
        assert await w.answer(session, again, ack=False, code="CREDENTIAL_SET_INVALID") == "credential_nack"
        assert rows(database, "SELECT result, error_code FROM node_credential_status") == [("nack", "CREDENTIAL_SET_INVALID")]
        assert await w.consumer.on_message(session, pb.NodeMessage(heartbeat=pb.Heartbeat(sequence=1)), w.now[0]) is None

    run(database, scenario)


def test_a_message_with_no_result_ends_the_stream_after_120_seconds_and_a_stray_result_is_ignored(database: str) -> None:
    set_id = UUID(insert_set(database, "timeout"))

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        session = w.session("edge-1", set_id)
        await w.declare(session)
        [full] = await w.pump(session, after_snapshot=True)
        assert w.consumer.expired(session, w.now[0] + 119.9) is None
        assert w.consumer.expired(session, w.now[0] + 120.0) == "credential_apply_timeout"
        assert w.consumer.wake_at(session, w.now[0]) == pytest.approx(w.now[0] + 120.0)
        stray = pb.CredentialApplyResult(key_set_id=KEY_SET, epoch=1, generation=99, status=pb.APPLY_STATUS_ACK)
        assert await w.consumer.on_message(session, pb.NodeMessage(credential_result=stray), w.now[0]) is None
        unknown = pb.CredentialApplyResult(key_set_id="nothing", epoch=1, generation=1, status=pb.APPLY_STATUS_ACK)
        assert await w.consumer.on_message(session, pb.NodeMessage(credential_result=unknown), w.now[0]) is None
        assert rows(database, "SELECT count(*) FROM node_credential_status") == [(0,)]
        assert full.credential_set.generation == generation_of(database, set_id)

    run(database, scenario)


def test_sixteen_full_sets_at_most_are_written_at_once_over_all_streams(database: str) -> None:
    set_id = UUID(insert_set(database, "gate"))

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        sessions = [w.session(f"edge-{n}", set_id) for n in range(20)]
        for session in sessions:
            await w.declare(session)
        release = asyncio.Event()
        started: list[str] = []

        async def slow_pump(session: Session) -> None:
            async def write(message: pb.ControlMessage) -> None:
                started.append(session.node_id)  # a write that takes as long as the test wants
                await release.wait()

            await w.consumer.pump(session, write, w.now[0], after_snapshot=True)

        tasks = [asyncio.create_task(slow_pump(session)) for session in sessions]
        deadline = asyncio.get_running_loop().time() + 5
        while len(started) < 16 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)  # the others had every chance to start
        gate = w.consumer.gate
        assert len(started) == 16 and len(gate.holding) == 16
        waiting = {ticket[0][0] for ticket in gate.queue}  # a ticket is the stream's: (node id, stream number), key set
        assert len(waiting) == 4 and waiting.isdisjoint(started)
        release.set()
        await asyncio.gather(*tasks)
        assert gate.holding == set() and len(started) == 16
        for node_id in waiting:  # the four that waited are sent theirs once places are free
            [message] = await w.pump(w.sessions.by_node[node_id], after_snapshot=True)
            assert message.credential_set.key_set_id == KEY_SET
        assert not gate.queue and gate.holding == set()

    run(database, scenario)


def test_a_state_read_after_the_heads_moves_the_head_so_the_lane_does_not_look_ahead_of_the_database(database: str) -> None:
    set_id = UUID(insert_set(database, "ahead"))
    register_node(database, "edge-1", str(set_id))

    async def scenario(w: World) -> None:
        lookup = await seed(database, set_id)
        session = w.session("edge-1", set_id)
        await w.declare(session)
        before = generation_of(database, set_id)
        await change(database, set_id, lookup)  # a generation commits after the heads were read
        assert w.consumer.head(set_id, KEY_SET).generation == before  # type: ignore[union-attr]
        [full] = await w.pump(session, after_snapshot=True)
        assert full.credential_set.generation == before + 1
        assert w.consumer.head(set_id, KEY_SET).generation == before + 1  # type: ignore[union-attr]
        await w.answer(session, full)
        w.now[0] += 1.0
        assert await w.pump(session, after_snapshot=True) == []  # not "a set from the future": no second full set

    run(database, scenario)


def test_a_head_moved_by_a_state_load_claims_the_time_the_read_began(database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    set_id = UUID(insert_set(database, "stamp"))

    async def scenario(w: World) -> None:
        lookup = await seed(database, set_id)
        session = w.session("edge-1", set_id)
        await w.declare(session)
        await change(database, set_id, lookup)  # a generation commits after the heads were read
        real = consumer_module.load_state

        async def slow(*args: Any, **kwargs: Any) -> Any:
            w.now[0] += 30.0  # the load takes long: what it read is as old as its start
            return await real(*args, **kwargs)

        monkeypatch.setattr(consumer_module, "load_state", slow)
        began = w.now[0]
        [full] = await w.pump(session, after_snapshot=True)
        head = w.consumer.head(set_id, KEY_SET)
        assert head is not None and head.generation == full.credential_set.generation
        assert head.checked_at == began  # a beacon never claims more freshness than the read had
        # A read of the heads that began before a load moved the head never steps back from it; a later read does.
        key = (set_id, KEY_SET)
        w.consumer.heads[key] = dataclasses.replace(head, generation=head.generation + 5)
        w.consumer._moved[key] = w.now[0]
        await w.consumer.refresh()
        assert w.consumer.head(set_id, KEY_SET).generation == head.generation + 5  # type: ignore[union-attr]
        w.now[0] += 1.0
        await w.consumer.refresh()
        assert w.consumer.head(set_id, KEY_SET) == dataclasses.replace(head, checked_at=w.now[0])

    run(database, scenario)


async def add_consumer(dsn: str, set_id: UUID, name: str) -> None:
    conn = await connect(dsn)
    try:
        async with conn.transaction():
            await conn.execute("SELECT 1 FROM key_sets WHERE set_id = %s AND id = %s FOR UPDATE", (set_id, KEY_SET))
            await store.create_consumer(conn, set_id, KEY_SET, name, "tenant-x", None, ["s"], [], "test")
            await store.commit_change(conn, set_id, KEY_SET, [("upsert_consumer", name)])
    finally:
        await conn.close()


def test_a_state_load_never_moves_the_head_back_from_one_a_later_read_set(database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    set_id = UUID(insert_set(database, "no-step-back"))

    async def scenario(w: World) -> None:
        lookup = await seed(database, set_id)
        session = w.session("edge-1", set_id)
        await w.declare(session)
        before = w.consumer.head(set_id, KEY_SET).generation  # type: ignore[union-attr]
        await change(database, set_id, lookup)  # a generation commits after the heads were read
        real = consumer_module.load_state

        async def load_then_race(*args: Any, **kwargs: Any) -> Any:
            state = await real(*args, **kwargs)  # it sees that generation
            await add_consumer(database, set_id, "late")  # and one more commits while the load runs
            w.now[0] += 1.0
            await w.consumer.refresh()  # a read of the heads that began after the load: it sees the newest
            return state

        monkeypatch.setattr(consumer_module, "load_state", load_then_race)
        [full] = await w.pump(session, after_snapshot=True)
        assert full.credential_set.generation == before + 1
        assert w.consumer.head(set_id, KEY_SET).generation == before + 2  # type: ignore[union-attr]

    run(database, scenario)


def test_a_key_set_that_is_no_longer_declared_gives_up_its_place_at_the_gate(database: str) -> None:
    set_id = UUID(insert_set(database, "undeclare"))

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        session = w.session("edge-1", set_id)
        await w.declare(session)
        w.consumer.gate.queue[(("edge-1", session.lane_state.stream), KEY_SET)] = None
        await w.declare(session, 2, needs=())
        assert not w.consumer.gate.queue and session.lane_state.lanes == {}

    run(database, scenario)


def test_a_key_set_is_sent_while_the_nodes_desired_or_newest_revision_declares_it(database: str) -> None:
    set_id = UUID(insert_set(database, "union"))

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        conn = await connect(database)
        try:
            async with conn.transaction():
                await store.create_key_set(conn, set_id, "internal", 366, "test")
        finally:
            await conn.close()
        session = w.session("edge-1", set_id)
        desired = dataclasses.replace(snapshot_of(set_id, 1), needs=(KEY_SET,))
        newest = dataclasses.replace(snapshot_of(set_id, 2), needs=("internal",))
        await w.consumer.declare(session, [desired])
        [full] = await w.pump(session, after_snapshot=True)
        await w.answer(session, full)
        await w.consumer.declare(session, [newest, desired])  # a halted canary: the node's desired revision still declares it
        assert set(session.lane_state.lanes) == {KEY_SET, "internal"}
        assert session.lane_state.lanes[KEY_SET].held == (full.credential_set.epoch, full.credential_set.generation)
        await w.consumer.declare(session, [newest])  # neither declares it any more: least privilege
        assert set(session.lane_state.lanes) == {"internal"}

    run(database, scenario)


def fill_the_gate(w: World) -> None:
    for n in range(lane_module.FULL_SEND_LIMIT):
        assert w.consumer.gate.acquire((("busy", n), "elsewhere"))


def test_a_lane_that_stops_asking_for_a_full_set_gives_up_its_place_in_line(database: str) -> None:
    set_id = UUID(insert_set(database, "stale-ticket"))

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        fill_the_gate(w)
        first = w.session("edge-1", set_id)
        await w.declare(first)
        assert await w.pump(first, after_snapshot=True) == [] and len(w.consumer.gate.queue) == 1  # it waits in line
        conn = await connect(database)
        try:  # the key set is deleted while the stream is open: the lane has nothing left to send
            async with conn.transaction():
                await store.mark_deleted(conn, set_id, KEY_SET)
        finally:
            await conn.close()
        await w.consumer.refresh()
        assert await w.pump(first, after_snapshot=True) == []
        assert not w.consumer.gate.queue  # its place does not stay at the front of the line for as long as the stream lives

    run(database, scenario)


def test_a_superseded_stream_that_ends_leaves_the_new_streams_place_at_the_gate(database: str) -> None:
    set_id = UUID(insert_set(database, "superseded"))

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        fill_the_gate(w)
        old = w.session("edge-1", set_id)
        new = w.session("edge-1", set_id)  # the node reconnected: the new stream supersedes the old one
        await w.declare(new)
        assert await w.pump(new, after_snapshot=True) == [] and len(w.consumer.gate.queue) == 1
        w.consumer.close(old)  # the old stream's handler ends after the new stream asked
        assert len(w.consumer.gate.queue) == 1
        w.consumer.close(new)
        assert not w.consumer.gate.queue

    run(database, scenario)


def test_a_real_stream_gets_its_key_set_first_and_its_snapshot_only_after_the_acknowledgement(
    database: str, make_settings: Any, distributor_section: dict[str, Any], secrets_section: dict[str, Any], start_distributor: Any, connect_node: Any
) -> None:
    """The wiring end to end for one node: the host's lanes are the core's, the snapshot waits in `credentials_pending`,
    the set arrives, and the snapshot follows the acknowledgement. The streams in full are tested with real nodes elsewhere."""
    from conftest import publish_document

    set_id = insert_set(database, "wired")
    register_node(database, "edge-1", set_id)
    asyncio.run(seed(database, UUID(set_id)))
    document = {"apiVersion": "gateway.example.org/v1alpha1", "kind": "GatewayConfig", "spec": {"routes": [], "credential_sets": [{"id": KEY_SET, "kind": "api_key"}]}}
    publish_document(database, set_id, document)
    running = start_distributor(settings=make_settings(distributor=distributor_section, secrets=secrets_section))
    node = connect_node(running, "edge-1", capabilities=("routing", "managed", "credential_sets"))
    seen: list[str] = []
    full: pb.CredentialSet | None = None
    while full is None:
        message = node.recv()
        assert message is not None, f"stream ended: {node.ended()}"
        kind = message.WhichOneof("payload")
        seen.append(kind or "")
        assert kind != "snapshot", "the snapshot was sent before the key set it declares was acknowledged"
        if kind == "credential_set":
            full = message.credential_set
    result = pb.CredentialApplyResult(node_id="edge-1", key_set_id=full.key_set_id, epoch=full.epoch, generation=full.generation, status=pb.APPLY_STATUS_ACK)
    node.send(pb.NodeMessage(credential_result=result))
    snapshot = node.snapshot()
    assert snapshot.revision.generation == 1 and list(snapshot.required_capabilities) == ["routing", "managed", "credential_sets"]
    [(held,)] = rows(database, "SELECT held_reason FROM node_status WHERE node_id = 'edge-1'")
    assert held is None
    assert rows(database, "SELECT result, generation FROM node_credential_status WHERE node_id = 'edge-1'") == [("ack", full.generation)]


def test_a_result_from_a_node_that_was_removed_meanwhile_is_not_an_error_of_the_stream(database: str) -> None:
    set_id = UUID(insert_set(database, "removed"))  # the node is not registered: there is no row a result could be written to

    async def scenario(w: World) -> None:
        await seed(database, set_id)
        session = w.session("edge-1", set_id)
        await w.declare(session)
        [full] = await w.pump(session, after_snapshot=True)
        assert await w.answer(session, full) is None  # the stream goes on until the registration check closes it
        assert w.consumer.releasable(session, await w.declare(session))
        assert rows(database, "SELECT count(*) FROM node_credential_status") == [(0,)]

    run(database, scenario)
