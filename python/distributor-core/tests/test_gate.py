"""The two options the Kubernetes controller needs and the control plane leaves off: the source gate
(`SourceGate`, K1 spec §11.3) and the first heartbeat sent at once (§11.1)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import grpc
import pytest
from support import SET_A, Node, apply_result, eventually, hello, make_core

from gateway_distributor import sessions
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.testing import MemoryView, ToggleGate, snapshot_of

UNAVAILABLE = grpc.StatusCode.UNAVAILABLE


def run(scenario: Callable[[], Awaitable[None]]) -> None:
    asyncio.run(scenario())


def test_a_standby_and_an_unhealthy_source_refuse_the_hello() -> None:
    async def scenario() -> None:
        gate = ToggleGate(serving=False)
        core, _, registry, status = make_core(gate=gate)
        registry.nodes["edge-1"] = SET_A
        standby = Node(core, "edge-1")
        standby.send(hello("edge-1"))
        assert await standby.ended() == (UNAVAILABLE, "not_leader")
        gate.set(serving=True, healthy=False)
        sick = Node(core, "edge-1")
        sick.send(hello("edge-1"))
        assert await sick.ended() == (UNAVAILABLE, "source_unhealthy")
        assert status.events == [], "nothing is recorded for a stream that was refused"

    run(scenario)


def test_a_standby_and_an_unhealthy_source_answer_a_node_their_registry_does_not_know_the_same_way() -> None:
    async def scenario() -> None:
        gate = ToggleGate(serving=False)
        core, _, registry, status = make_core(gate=gate)  # an empty registry: edge-9 is not registered
        standby = Node(core, "edge-9")
        assert await standby.ended() == (UNAVAILABLE, "not_leader")
        gate.set(serving=True, healthy=False)
        registry.fail = "source_down"  # a registry that cannot answer does not change the gate's answer either
        sick = Node(core, "edge-9")
        assert await sick.ended() == (UNAVAILABLE, "source_unhealthy")
        gate.set(healthy=True)
        registry.fail = None
        stranger = Node(core, "edge-9")
        assert await stranger.ended() == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
        assert status.events == []

    run(scenario)


def test_the_host_is_told_the_code_of_every_refused_stream_and_of_no_stream_that_opened() -> None:
    async def scenario() -> None:
        refused: list[str] = []
        gate = ToggleGate(serving=False)
        core, _, registry, _ = make_core(gate=gate, on_refused=refused.append)
        registry.nodes["edge-1"] = SET_A
        assert await Node(core, "edge-1").ended() == (UNAVAILABLE, "not_leader")
        gate.set(serving=True, healthy=False)
        assert await Node(core, "edge-1").ended() == (UNAVAILABLE, "source_unhealthy")
        gate.set(healthy=True)
        assert await Node(core, "edge-9").ended() == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
        mismatch = Node(core, "edge-1")
        mismatch.send(hello("edge-2"))
        assert await mismatch.ended() == (grpc.StatusCode.PERMISSION_DENIED, "node_id_mismatch")
        opened = Node(core, "edge-1")
        opened.send(hello("edge-1"))
        await eventually(lambda: "edge-1" in core.sessions.by_node)
        await opened.close()  # a stream that ends after it opened is not a refusal
        assert refused == ["not_leader", "source_unhealthy", "node_not_registered", "node_id_mismatch"]

    run(scenario)


def test_the_gate_is_read_at_every_heartbeat_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions, "HEARTBEAT_SECONDS", 0.1)

    async def scenario() -> None:
        gate = ToggleGate()
        core, _, registry, status = make_core(gate=gate)
        registry.nodes["edge-1"] = SET_A
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        assert (await node.next()).heartbeat.sequence == 1
        gate.set(healthy=False)
        assert await node.ended() == (UNAVAILABLE, "source_unhealthy")
        assert status.names()[-1] == "closed"
        again = Node(core, "edge-1")
        gate.set(healthy=True, serving=False)
        again.send(hello("edge-1"))
        assert await again.ended() == (UNAVAILABLE, "not_leader")

    run(scenario)


def test_the_first_heartbeat_comes_at_once_only_when_the_host_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions, "HEARTBEAT_SECONDS", 30.0)

    async def scenario() -> None:
        quiet, _, registry, _ = make_core()
        registry.nodes["edge-1"] = SET_A
        node = Node(quiet, "edge-1")
        node.send(hello("edge-1"))
        await node.silence(0.3)
        await node.close()
        eager, _, registry, _ = make_core(immediate_heartbeat=True)
        registry.nodes["edge-1"] = SET_A
        node = Node(eager, "edge-1")
        node.send(hello("edge-1"))
        assert (await node.next(1.0)).heartbeat.sequence == 1
        await node.close()

    run(scenario)


def written_snapshots(node: Node) -> list[pb.Snapshot]:
    """The snapshots the core wrote to the node so far."""
    found: list[pb.Snapshot] = []
    while not node.context.written.empty():
        message = node.context.written.get_nowait()
        if message.WhichOneof("payload") == "snapshot":
            found.append(message.snapshot)
    return found


def test_an_offer_made_after_the_gate_closed_is_not_written() -> None:
    async def scenario() -> None:
        gate = ToggleGate()
        core, _, registry, status = make_core(gate=gate)
        registry.nodes["edge-1"] = SET_A
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        await eventually(lambda: "accepted" in status.names())
        gate.set(healthy=False)
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 1)))
        assert await node.ended() == (UNAVAILABLE, "source_unhealthy")
        assert written_snapshots(node) == []

    run(scenario)


def test_a_retry_after_the_gate_closed_is_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions, "RETRY_FIRST_SECONDS", 0.1)

    async def scenario() -> None:
        gate = ToggleGate()
        core, source, registry, status = make_core(gate=gate)
        registry.nodes["edge-1"] = SET_A
        source.views[SET_A] = MemoryView(SET_A, default=snapshot_of(SET_A, 1))
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        first = await node.next_snapshot()
        node.send(apply_result(first, ack=False, codes=("RELOAD_BUSY",)))
        await eventually(lambda: "result" in status.names())
        gate.set(serving=False)  # the retry is due 0.1 s after the answer
        assert await node.ended() == (UNAVAILABLE, "not_leader")
        assert written_snapshots(node) == []

    run(scenario)


def test_the_snapshot_that_waited_for_an_answer_is_not_written_after_the_gate_closed() -> None:
    async def scenario() -> None:
        gate = ToggleGate()
        core, source, registry, status = make_core(gate=gate)
        registry.nodes["edge-1"] = SET_A
        source.views[SET_A] = MemoryView(SET_A, default=snapshot_of(SET_A, 1))
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        first = await node.next_snapshot()
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 2)))  # the first is in flight: this waits
        await eventually(lambda: core.sessions.by_node["edge-1"].waiting is not None)
        gate.set(healthy=False)
        node.send(apply_result(first))
        assert await node.ended() == (UNAVAILABLE, "source_unhealthy")
        assert written_snapshots(node) == []

    run(scenario)
