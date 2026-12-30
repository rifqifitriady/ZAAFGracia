"""The points where a host's lanes join a stream (`interfaces.LaneHost`): a snapshot that waits for a lane, messages
the lane writes before and after it, a message the core does not own, and a lane that ends the stream. The host
here is a fake: what a real lane sends is the host's business."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import Any

import grpc
from support import SET_A, Node, apply_result, eventually, hello, make_core

from gateway_distributor.interfaces import NoLanes
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.sessions import Session
from gateway_distributor.snapshot import SetSnapshot
from gateway_distributor.testing import MemoryView, ToggleGate, snapshot_of

UNAVAILABLE, DEADLINE = grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED


def run(scenario: Callable[[], Awaitable[None]]) -> None:
    asyncio.run(scenario())


class FakeLanes(NoLanes):
    """Holds every snapshot that `needs` something until `release` is set, and records every call."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.release = False
        self.owed: list[pb.ControlMessage] = []
        self.end_with: str | None = None
        self.expire_with: str | None = None
        self.seen: list[str] = []

    def open(self, session: Session) -> None:
        self.calls.append("open")
        session.lane_state = "state"

    def close(self, session: Session) -> None:
        self.calls.append("close")

    async def declare(self, session: Session, snapshots: Sequence[SetSnapshot]) -> None:
        self.calls.append("declare " + " ".join(str(snapshot.generation) for snapshot in snapshots))

    async def hold_reason(self, session: Session, snapshot: SetSnapshot) -> str | None:
        return "lane_pending" if snapshot.needs and not self.release else None

    def releasable(self, session: Session, snapshot: SetSnapshot) -> bool:
        return self.release

    async def pump(self, session: Session, write: Callable[[pb.ControlMessage], Awaitable[None]], now: float, *, after_snapshot: bool) -> None:
        if after_snapshot and self.owed:
            for message in self.owed:
                await write(message)
            self.owed = []

    def wake_at(self, session: Session, now: float) -> float | None:
        return now if self.owed else None

    def expired(self, session: Session, now: float) -> str | None:
        return self.expire_with

    async def on_message(self, session: Session, message: pb.NodeMessage, now: float) -> str | None:
        self.seen.append(message.WhichOneof("payload") or "")
        return self.end_with


def serving(lanes: FakeLanes, *, needs: tuple[str, ...] = ()) -> Any:
    core, source, registry, status = make_core(lanes=lanes)
    registry.nodes["edge-1"] = SET_A
    snapshot = snapshot_of(SET_A, 1)
    if needs:
        snapshot = replace(snapshot, needs=needs)
    source.views[SET_A] = MemoryView(SET_A, default=snapshot)
    return core, source, status


def test_a_snapshot_that_waits_for_a_lane_is_held_and_sent_when_the_lane_releases_it() -> None:
    async def scenario() -> None:
        lanes = FakeLanes()
        core, _, status = serving(lanes, needs=("partners",))
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        await eventually(lambda: ("held", "edge-1", "lane_pending") in status.events)
        await node.silence(0.3)
        lanes.release = True
        session = core.sessions.by_node["edge-1"]
        session.poke_lane()
        snapshot = await node.next_snapshot()
        assert snapshot.revision.generation == 1
        node.send(apply_result(snapshot))
        await node.close()
        assert lanes.calls[0] == "open" and lanes.calls[-1] == "close"
        assert "declare 1" in lanes.calls

    run(scenario)


def test_messages_a_lane_owes_are_written_after_the_snapshot_and_a_host_without_lanes_changes_nothing() -> None:
    async def scenario() -> None:
        lanes = FakeLanes()
        lanes.owed = [pb.ControlMessage(heartbeat=pb.Heartbeat(sequence=77))]
        core, _, _ = serving(lanes)
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        order = []
        while len(order) < 2:
            order.append((await node.next()).WhichOneof("payload"))
        assert order == ["snapshot", "heartbeat"]
        await node.close()
        plain, _, _, _ = make_core()
        assert isinstance(plain.lanes, NoLanes)

    run(scenario)


def test_a_closed_gate_stops_a_message_a_lane_owes_like_any_other_write() -> None:
    async def scenario() -> None:
        lanes, gate = FakeLanes(), ToggleGate()
        core, source, registry, _ = make_core(lanes=lanes, gate=gate)
        registry.nodes["edge-1"] = SET_A
        source.views[SET_A] = MemoryView(SET_A, default=snapshot_of(SET_A, 1))
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        node.send(apply_result(await node.next_snapshot()))
        gate.set(serving=False)
        lanes.owed = [pb.ControlMessage(heartbeat=pb.Heartbeat(sequence=77))]
        core.sessions.by_node["edge-1"].poke_lane()
        assert await node.ended() == (UNAVAILABLE, "not_leader")
        assert node.context.written.empty(), "the lane's message was not written"

    run(scenario)


def test_a_message_the_core_does_not_own_goes_to_the_lane_and_a_reason_ends_the_stream() -> None:
    async def scenario() -> None:
        lanes = FakeLanes()
        core, _, _ = serving(lanes)
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        await node.next_snapshot()
        node.send(pb.NodeMessage(credential_result=pb.CredentialApplyResult(key_set_id="partners")))
        await eventually(lambda: lanes.seen == ["credential_result"])
        lanes.end_with = "lane_nack"
        node.send(pb.NodeMessage(credential_result=pb.CredentialApplyResult(key_set_id="partners")))
        assert await node.ended() == (UNAVAILABLE, "lane_nack")

    run(scenario)


def test_a_lane_that_expires_ends_the_stream_with_its_reason() -> None:
    async def scenario() -> None:
        lanes = FakeLanes()
        lanes.expire_with = "lane_timeout"
        core, _, _ = serving(lanes)
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        assert await node.ended() == (DEADLINE, "lane_timeout")

    run(scenario)


def test_a_newer_snapshot_replaces_the_one_that_waits_for_a_lane() -> None:
    async def scenario() -> None:
        lanes = FakeLanes()
        core, _, status = serving(lanes, needs=("partners",))
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        await eventually(lambda: ("held", "edge-1", "lane_pending") in status.events)
        session = core.sessions.by_node["edge-1"]
        assert session.deferred is not None and session.deferred.generation == 1
        session.offer(snapshot_of(SET_A, 2))  # a newer revision that needs nothing
        snapshot = await node.next_snapshot()
        assert snapshot.revision.generation == 2 and session.deferred is None
        lanes.release = True
        session.poke_lane()
        await node.silence(0.3)  # the one that waited is never sent after it
        await node.close()

    run(scenario)


def test_a_snapshot_that_waits_for_a_lane_is_dropped_when_the_nodes_desired_revision_goes_back() -> None:
    async def scenario() -> None:
        lanes = FakeLanes()
        core, _, status = serving(lanes, needs=("partners",))
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        await eventually(lambda: ("held", "edge-1", "lane_pending") in status.events)
        session = core.sessions.by_node["edge-1"]
        session.offer(snapshot_of(SET_A, 0))  # not newer than what the stream has: the desired revision went back (a halted rollout)
        await eventually(lambda: ("held", "edge-1", None) in status.events and session.deferred is None)
        lanes.release = True
        session.poke_lane()
        await node.silence(0.3)  # nothing is sent: the node keeps what it runs
        await node.close()

    run(scenario)


def test_a_retract_drops_a_waiting_snapshot_that_is_no_longer_desired() -> None:
    session = Session("edge-1", SET_A, None, None, "test")  # type: ignore[arg-type]
    waiting = snapshot_of(SET_A, 3)
    session.deferred = waiting
    session.retract(snapshot_of(SET_A, 3))
    assert session.deferred is waiting  # the same revision stays
    session.retract(snapshot_of(SET_A, 2))
    assert session.deferred is None
    session.deferred = waiting
    session.retract(None)
    assert session.deferred is None


def test_a_poke_is_one_turn_however_many_times_it_is_asked() -> None:
    session = Session("edge-1", SET_A, None, None, "test")  # type: ignore[arg-type]
    session.poke_lane()
    session.poke_lane()
    assert session.events.qsize() == 1 and session.events.get_nowait() == ("lane", None)


class Declared(NoLanes):
    """Records what the stream's lanes are declared for, and holds a snapshot that needs B."""

    def __init__(self) -> None:
        self.declared: list[list[tuple[int, tuple[str, ...]]]] = []

    async def declare(self, session: Session, snapshots: Sequence[SetSnapshot]) -> None:
        self.declared.append([(snapshot.generation, snapshot.needs) for snapshot in snapshots])

    async def hold_reason(self, session: Session, snapshot: SetSnapshot) -> str | None:
        return "credentials_pending" if "B" in snapshot.needs else None


def test_lanes_serve_what_the_nodes_desired_or_newest_revision_declares() -> None:
    async def scenario() -> None:
        lanes = Declared()
        core, source, registry, status = make_core(lanes=lanes)
        registry.nodes["edge-1"] = SET_A
        running = replace(snapshot_of(SET_A, 1), needs=("A",))
        source.views[SET_A] = MemoryView(SET_A, default=running)
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        node.send(apply_result(await node.next_snapshot()))
        session = core.sessions.by_node["edge-1"]
        await eventually(lambda: session.in_flight is None)
        session.offer(replace(snapshot_of(SET_A, 2), needs=("B",)))  # a canary revision that declares B instead of A
        await eventually(lambda: ("held", "edge-1", "credentials_pending") in status.events)
        assert lanes.declared == [[(1, ("A",))], [(2, ("B",))]]
        session.offer(running)  # the rollout halts: the node's desired revision is the one it runs, which declares A
        await eventually(lambda: ("held", "edge-1", None) in status.events)
        await eventually(lambda: lanes.declared[-1] == [(2, ("B",)), (1, ("A",))])
        session.retract(None)  # the set's plan is gone: the node has no desired revision, the newest stays
        await eventually(lambda: lanes.declared[-1] == [(2, ("B",))])
        await node.close()

    run(scenario)
