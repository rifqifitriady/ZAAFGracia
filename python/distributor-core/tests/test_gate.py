"""The two options the Kubernetes controller needs and the control plane leaves off: the source gate
(`SourceGate`, K1 spec §11.3) and the first heartbeat sent at once (§11.1)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import grpc
import pytest
from support import SET_A, Node, hello, make_core

from gateway_distributor import sessions
from gateway_distributor.testing import ToggleGate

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
