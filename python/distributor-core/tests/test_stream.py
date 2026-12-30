"""One stream through the core, with in-memory doubles for the host and an in-process stand-in for the
gRPC call (`support.FakeContext`): no database, no network, no certificates on disk."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from typing import Any

import grpc
import pytest
from support import SET_A, Node, apply_result, eventually, hello, make_core

from gateway_distributor import sessions
from gateway_distributor.interfaces import NoLanes
from gateway_distributor.sessions import Session
from gateway_distributor.snapshot import SetSnapshot
from gateway_distributor.testing import (
    MemoryPin,
    MemoryPinRef,
    MemoryRegistry,
    MemorySecrets,
    MemorySource,
    MemoryView,
    RecordingStatus,
    snapshot_of,
)

UNAVAILABLE, DENIED = grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.PERMISSION_DENIED


def run(scenario: Callable[[], Awaitable[None]]) -> None:
    asyncio.run(scenario())


def serving(*generations: int, nodes: tuple[str, ...] = ("edge-1",)) -> tuple[Any, MemorySource, MemoryRegistry, RecordingStatus]:
    core, source, registry, status = make_core()
    registry.nodes.update({node: SET_A for node in nodes})
    if generations:
        source.views[SET_A] = MemoryView(SET_A, default=snapshot_of(SET_A, generations[-1]))
    return core, source, registry, status


def test_a_registered_node_gets_the_sets_snapshot_and_its_result_is_recorded() -> None:
    async def scenario() -> None:
        core, _, _, status = serving(1)
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        snapshot = await node.next_snapshot()
        assert (snapshot.revision.source_id, snapshot.revision.snapshot_id) == (f"control-plane:{SET_A}", f"{SET_A}/1/1")
        assert snapshot.payload_format == "gateway.example.org/v1alpha1+json"
        node.send(apply_result(snapshot))
        await eventually(lambda: "result" in status.names())
        await node.close()
        assert status.names() == ["accepted", "compatibility", "sent", "result", "closed"]

    run(scenario)


def test_open_streams_lists_the_handlers_of_the_streams_that_are_open() -> None:
    async def scenario() -> None:
        core, _, _, _ = serving(1)
        assert core.open_streams == frozenset()
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        await node.next_snapshot()
        assert isinstance(core.open_streams, frozenset) and len(core.open_streams) == 1
        await node.close()
        await eventually(lambda: not core.open_streams)

    run(scenario)


def test_the_source_prefix_of_a_snapshot_names_the_source_in_the_revision() -> None:
    async def scenario() -> None:
        core, source, _, _ = serving()
        source.views[SET_A] = MemoryView(SET_A, default=snapshot_of(SET_A, 4, source_prefix="kubernetes"))
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        assert (await node.next_snapshot()).revision.source_id == f"kubernetes:{SET_A}"
        await node.close()

    run(scenario)


def test_an_unregistered_node_is_refused_and_a_registry_outage_asks_the_node_to_back_off() -> None:
    async def scenario() -> None:
        core, _, registry, status = serving(1)
        stranger = Node(core, "edge-9")
        assert await stranger.ended() == (DENIED, "node_not_registered")
        registry.fail = "source_down"
        node = Node(core, "edge-1")
        assert await node.ended() == (UNAVAILABLE, "source_down")
        assert status.events == [], "nothing is recorded for a stream that was never accepted"

    run(scenario)


def test_a_status_sink_that_does_not_accept_refuses_the_stream() -> None:
    async def scenario() -> None:
        core, _, _, status = serving(1)
        status.accept = False
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        assert await node.ended() == (DENIED, "node_not_registered")

    run(scenario)


def test_a_hello_for_another_node_is_refused() -> None:
    async def scenario() -> None:
        core, _, _, _ = serving(1)
        node = Node(core, "edge-1")
        node.send(hello("edge-2"))
        assert await node.ended() == (DENIED, "node_id_mismatch")

    run(scenario)


def test_a_source_that_fails_ends_the_stream_with_its_code() -> None:
    async def scenario() -> None:
        core, source, _, status = serving(1)
        source.fail = "source_down"
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        assert await node.ended() == (UNAVAILABLE, "source_down")
        assert status.names()[-1] == "closed"

    run(scenario)


def test_each_node_is_offered_its_own_desired_snapshot_and_a_pushed_view_reaches_the_streams() -> None:
    async def scenario() -> None:
        core, source, _, _ = serving(nodes=("edge-1", "edge-2"))
        two, three = snapshot_of(SET_A, 2), snapshot_of(SET_A, 3)
        source.views[SET_A] = MemoryView(SET_A, default=two, per_node={"edge-2": None})
        first, second = Node(core, "edge-1"), Node(core, "edge-2")
        first.send(hello("edge-1"))
        second.send(hello("edge-2"))
        got = await first.next_snapshot()
        assert got.revision.generation == 2
        await second.silence(0.3)  # a node with no desired snapshot is offered nothing
        first.send(apply_result(got))
        core.sessions.offer(MemoryView(SET_A, default=three))
        assert (await first.next_snapshot()).revision.generation == 3
        assert (await second.next_snapshot()).revision.generation == 3
        await first.close()
        await second.close()

    run(scenario)


def test_a_snapshot_the_node_cannot_run_is_not_sent_and_the_gap_is_recorded() -> None:
    async def scenario() -> None:
        core, source, _, status = serving()
        source.views[SET_A] = MemoryView(SET_A, default=snapshot_of(SET_A, 1, required=("routing", "managed", "lua_plugins")))
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        await eventually(lambda: ("compatibility", "edge-1", ["lua_plugins"]) in status.events)
        await node.silence(0.3)
        await node.close()
        assert "sent" not in status.names()

    run(scenario)


def test_a_temporary_nack_is_sent_again_and_a_permanent_one_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions, "RETRY_FIRST_SECONDS", 0.1)

    async def scenario() -> None:
        core, _, _, _ = serving(1)
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        first = await node.next_snapshot()
        node.send(apply_result(first, ack=False, codes=("RELOAD_BUSY",)))
        again = await node.next_snapshot()
        assert again.revision.snapshot_id == first.revision.snapshot_id
        node.send(apply_result(again, ack=False, codes=("INVALID_CONFIG",)))
        await node.silence(0.5)
        await node.close()

    run(scenario)


def test_a_newer_stream_of_the_same_node_supersedes_the_older_one() -> None:
    async def scenario() -> None:
        core, _, _, _ = serving(1)
        older = Node(core, "edge-1")
        older.send(hello("edge-1"))
        await older.next_snapshot()
        newer = Node(core, "edge-1")
        newer.send(hello("edge-1"))
        assert await older.ended() == (grpc.StatusCode.ABORTED, "superseded")
        await newer.next_snapshot()
        await newer.close()

    run(scenario)


def test_close_unregistered_closes_only_the_streams_that_lost_their_registration() -> None:
    async def scenario() -> None:
        core, _, _, _ = serving(1, nodes=("edge-1", "edge-2"))
        kept, moved = Node(core, "edge-1"), Node(core, "edge-2")
        kept.send(hello("edge-1"))
        moved.send(hello("edge-2"))
        await kept.next_snapshot()
        await moved.next_snapshot()
        core.close_unregistered(list(core.sessions.by_node.values()), {"edge-1": SET_A})
        assert await moved.ended() == (DENIED, "node_not_registered")
        await kept.silence(0.2)
        assert not kept.task.done()
        await kept.close()

    run(scenario)


def test_an_answer_about_an_older_stream_does_not_close_a_newer_stream_of_the_node() -> None:
    async def scenario() -> None:
        core, _, _, _ = serving(1)
        older = Node(core, "edge-1")
        older.send(hello("edge-1"))
        await older.next_snapshot()
        asked_about = list(core.sessions.by_node.values())  # what the host captured before it asked its registry
        newer = Node(core, "edge-1")
        newer.send(hello("edge-1"))
        assert await older.ended() == (grpc.StatusCode.ABORTED, "superseded")
        await newer.next_snapshot()
        core.close_unregistered(asked_about, {})  # the registry's answer, read while the older stream was open
        await newer.silence(0.3)
        assert not newer.task.done() and newer.context.aborted is None
        await newer.close()

    run(scenario)


# --- the secret bundle ----------------------------------------------------------------------------

VALUE = b"fake-value-one"
PIN = MemoryPin(MemoryPinRef("edge-cert", 1, hashlib.sha256(VALUE).digest()), "application/x-pem-file", VALUE)


def with_secret(secrets: MemorySecrets | None, *, tls: bytes = b"TLSv1.3") -> tuple[Any, RecordingStatus, Node]:
    core, source, registry, status = make_core(secrets=secrets)
    registry.nodes["edge-1"] = SET_A
    source.views[SET_A] = MemoryView(SET_A, default=snapshot_of(SET_A, 1, required=("routing", "managed", "secret_bundle"), pins=(PIN,)))
    node = Node(core, "edge-1", tls_version=tls)
    node.send(hello("edge-1"))
    return core, status, node


def test_the_bundle_is_opened_when_the_message_is_built_and_carries_its_digest() -> None:
    async def scenario() -> None:
        secrets = MemorySecrets()
        _, _, node = with_secret(secrets)
        snapshot = await node.next_snapshot()
        [material] = snapshot.secrets
        assert (material.secret_id, material.version, material.media_type, bytes(material.value)) == ("edge-cert", "1", "application/x-pem-file", VALUE)
        expected = hashlib.sha256(f"edge-cert 1 {hashlib.sha256(VALUE).hexdigest()}\n".encode()).digest()
        assert bytes(snapshot.secrets_sha256) == expected
        assert secrets.opened == ["edge-cert"]
        await node.close()

    run(scenario)


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ("tls12", "tls_version"),
        ("revoked", "secret_revoked"),
        ("broken", "secret_unavailable"),
        ("no_provider", "secret_provider_missing"),
    ],
)
def test_a_bundle_is_held_back_and_the_reason_is_recorded(setup: str, reason: str) -> None:
    async def scenario() -> None:
        secrets: MemorySecrets | None = MemorySecrets()
        assert secrets is not None
        tls = b"TLSv1.3"
        if setup == "tls12":
            tls = b"TLSv1.2"
        elif setup == "revoked":
            secrets.revoked_ids.add(("edge-cert", 1))
        elif setup == "broken":
            secrets.broken.add("edge-cert")
        else:
            secrets = None
        _, status, node = with_secret(secrets, tls=tls)
        await eventually(lambda: ("held", "edge-1", reason) in status.events)
        await node.silence(0.3)
        await node.close()
        assert "sent" not in status.names()

    run(scenario)


def test_a_snapshot_without_a_bundle_is_sent_on_a_stream_below_tls_13() -> None:
    async def scenario() -> None:
        core, _, _, _ = serving(1)
        node = Node(core, "edge-1", tls_version=b"TLSv1.2")
        node.send(hello("edge-1"))
        assert (await node.next_snapshot()).revision.generation == 1
        await node.close()

    run(scenario)


def test_no_value_reaches_the_log(capsys: pytest.CaptureFixture[str]) -> None:
    async def scenario() -> None:
        _, _, node = with_secret(MemorySecrets())
        await node.next_snapshot()
        await node.close()

    run(scenario)
    err = capsys.readouterr().err
    assert "snapshot_sent" in err, "the log reaches stderr, so its absence of the value means something"
    assert VALUE.decode() not in err


def test_the_snapshot_type_is_the_one_the_hosts_share() -> None:
    assert snapshot_of(SET_A, 1).__class__ is SetSnapshot


class Gated(NoLanes):
    """Lanes whose `hold_reason` waits for `proceed` when `block` is set: the stream is inside a send, before its write.
    It then answers with `reason`, a hold or none."""

    def __init__(self) -> None:
        self.block = False
        self.reason: str | None = None
        self.entered = asyncio.Event()
        self.proceed = asyncio.Event()

    async def hold_reason(self, session: Session, snapshot: SetSnapshot) -> str | None:
        if self.block:
            self.entered.set()
            await self.proceed.wait()
        return self.reason


async def running_on(core: Any, generation: int) -> Node:
    """A node that has been sent `generation` and acknowledged it."""
    node = Node(core, "edge-1")
    node.send(hello("edge-1"))
    first = await node.next_snapshot()
    assert first.revision.generation == generation
    node.send(apply_result(first))
    await eventually(lambda: core.sessions.by_node["edge-1"].in_flight is None)
    return node


def restored_to(generation: int) -> MemoryView:
    return MemoryView(SET_A, default=snapshot_of(SET_A, generation))


def test_a_restore_while_a_newer_revision_is_offered_but_not_sent_sends_nothing() -> None:
    async def scenario() -> None:
        core, _, _, status = serving(1)
        node = await running_on(core, 1)
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 2)))  # the loop has not taken it
        core.sessions.retract(SET_A, restored_to(1))  # a restore brings the old revision back in the same turn
        await node.silence(0.3)
        await node.close()
        assert [event for event in status.events if event[0] == "sent"] == [("sent", "edge-1", f"{SET_A}/1/1")]

    run(scenario)


def test_a_newer_offer_after_a_restore_still_goes_out() -> None:
    async def scenario() -> None:
        core, _, _, _ = serving(1)
        node = await running_on(core, 1)
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 2)))
        core.sessions.retract(SET_A, restored_to(1))
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 3)))
        assert (await node.next_snapshot()).revision.generation == 3
        await node.silence(0.3)  # and the revision the restore removed does not follow it
        await node.close()

    run(scenario)


def test_a_restore_that_lands_while_the_send_prepares_its_write_sends_nothing() -> None:
    async def scenario() -> None:
        lanes = Gated()
        core, source, registry, status = make_core(lanes=lanes)
        registry.nodes["edge-1"] = SET_A
        source.views[SET_A] = restored_to(1)
        node = await running_on(core, 1)
        lanes.block = True
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 2)))
        await asyncio.wait_for(lanes.entered.wait(), 5)  # the loop took the offer and is inside the send
        core.sessions.retract(SET_A, restored_to(1))
        lanes.proceed.set()
        await node.silence(0.3)
        await node.close()
        assert [event for event in status.events if event[0] == "sent"] == [("sent", "edge-1", f"{SET_A}/1/1")]

    run(scenario)


def test_a_revision_that_waits_behind_an_unanswered_one_is_not_sent_after_a_restore() -> None:
    async def scenario() -> None:
        core, _, _, _ = serving(1)
        node = Node(core, "edge-1")
        node.send(hello("edge-1"))
        first = await node.next_snapshot()  # generation 1 is sent and waits for its answer
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 2)))
        await eventually(lambda: core.sessions.by_node["edge-1"].waiting is not None)
        core.sessions.retract(SET_A, restored_to(1))
        node.send(apply_result(first))
        await node.silence(0.3)
        await node.close()

    run(scenario)


def test_a_temporary_nack_of_a_revision_a_restore_removed_while_it_was_unanswered_is_not_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions, "RETRY_FIRST_SECONDS", 0.05)

    async def scenario() -> None:
        core, _, _, _ = serving(1)
        node = await running_on(core, 1)
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 2)))
        second = await node.next_snapshot()  # in flight: it cannot be recalled
        core.sessions.retract(SET_A, restored_to(1))
        node.send(apply_result(second, ack=False, codes=("RELOAD_BUSY",)))
        await node.silence(0.5)
        await node.close()

    run(scenario)


def test_a_restore_that_follows_two_coalesced_offers_sends_the_restored_revision() -> None:
    async def scenario() -> None:
        core, _, _, _ = serving(1)
        node = await running_on(core, 1)
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 2)))
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 3)))  # the loop has taken neither: 3 replaces 2
        core.sessions.offer(restored_to(2))  # a pass that restores the plan to 2 offers it first, and the newer 3 stays
        core.sessions.retract(SET_A, restored_to(2))  # then retracts: 3 goes, and 2 must not go with it
        assert (await node.next_snapshot()).revision.generation == 2
        await node.silence(0.3)  # and the revision the restore removed does not follow it
        await node.close()

    run(scenario)


def test_a_temporary_nack_of_the_desired_revision_is_retried_after_a_restore_dropped_the_waiting_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions, "RETRY_FIRST_SECONDS", 0.05)

    async def scenario() -> None:
        core, _, _, _ = serving(1)
        node = await running_on(core, 1)
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 2)))
        second = await node.next_snapshot()  # in flight, unanswered
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 3)))
        await eventually(lambda: core.sessions.by_node["edge-1"].waiting is not None)
        core.sessions.retract(SET_A, restored_to(2))  # a restore makes the in-flight 2 the desired revision again: 3 must not wait for it
        node.send(apply_result(second, ack=False, codes=("RELOAD_BUSY",)))
        assert (await node.next_snapshot()).revision.generation == 2  # the retry of 2, not nothing and not 3
        await node.silence(0.3)
        await node.close()

    run(scenario)


def test_a_restore_that_lands_while_a_lane_decides_records_no_hold() -> None:
    async def scenario() -> None:
        lanes = Gated()
        core, source, registry, status = make_core(lanes=lanes)
        registry.nodes["edge-1"] = SET_A
        source.views[SET_A] = restored_to(1)
        node = await running_on(core, 1)
        lanes.block = True
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 2)))
        await asyncio.wait_for(lanes.entered.wait(), 5)
        core.sessions.retract(SET_A, restored_to(1))
        lanes.reason = "needs_keys"  # the lane answers after the restore, for a revision that is not the node's any more
        lanes.proceed.set()
        await node.silence(0.3)
        mine = core.sessions.by_node["edge-1"]
        await node.close()
        assert [event for event in status.events if event[0] == "held"] == []
        assert mine.deferred is None and mine.held is None

    run(scenario)


def test_a_restore_that_lands_while_a_lane_decides_opens_no_secret() -> None:
    async def scenario() -> None:
        lanes, secrets = Gated(), MemorySecrets()
        core, source, registry, _ = make_core(lanes=lanes, secrets=secrets)
        registry.nodes["edge-1"] = SET_A
        source.views[SET_A] = restored_to(1)
        node = await running_on(core, 1)
        lanes.block = True
        core.sessions.offer(MemoryView(SET_A, default=snapshot_of(SET_A, 2, required=("routing", "managed", "secret_bundle"), pins=(PIN,))))
        await asyncio.wait_for(lanes.entered.wait(), 5)
        core.sessions.retract(SET_A, restored_to(1))
        lanes.proceed.set()
        await node.silence(0.3)
        await node.close()
        assert secrets.opened == []

    run(scenario)
