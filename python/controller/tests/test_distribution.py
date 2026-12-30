"""The controller's host of the distributor core, over real mTLS gRPC on loopback (K1 design 11 and 12)."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import grpc
import pytest
from gateway_distributor import PAYLOAD_FORMAT, sessions
from gateway_distributor.codes import TEMPORARY_NACK_CODES
from gateway_distributor.digest import secrets_sha256
from gateway_distributor.errors import SourceError
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.proto.gateway.control.v1 import control_pb2_grpc as rpc
from gateway_distributor.snapshot import SecretOpenError, SetSnapshot
from pki import Pki
from test_ledger import HASH_A, NS, Rig as LedgerRig

from gateway_controller.distribution import (
    ACK_GRACE_SECONDS,
    MAX_NACK_CODES,
    UNKNOWN_CODE,
    Distribution,
    Nack,
    bounded_codes,
    make_core,
    source_reasons,
)
from gateway_controller.ledger import Revision, Want
from gateway_controller.ownership import PodAuthorization, PodLookup, set_id_for
from gateway_controller.settings import parse_settings
from gateway_controller.tls_secrets import HeldPin, HeldRef
from gateway_controller.validate import CODE_RE

LABELS = {"app": "public-dp"}
SET = set_id_for("test-eu1", NS, "public")
CAPS = ("routing", "managed", "kubernetes_source", "managed_staleness", "secret_bundle", "https_listeners")


def snapshot(generation: int, *, epoch: int = 1_800_000_000, pins: tuple[HeldPin, ...] = (), required: tuple[str, ...] = ("routing", "managed")) -> SetSnapshot:
    document = f'{{"generation":{generation}}}'.encode()
    return SetSnapshot(SET, epoch, generation, hashlib.sha256(document).digest(), document, required, 60, pins, "kubernetes")


def pin(name: str, value: bytes) -> HeldPin:
    digest = hashlib.sha256(value).digest()
    return HeldPin(HeldRef(name, int.from_bytes(digest[:8], "big"), digest), "application/x-pem-file", value)


class FakePods:
    """The pod informer of one namespace, as `PodAuthorization` sees it."""

    def __init__(self) -> None:
        self.pods: dict[str, dict[str, str]] = {}
        self.synced = True
        self.overflow = False

    def lookup(self, namespace: str, selector: str) -> PodLookup:
        return PodLookup(
            lambda ns, name: {"metadata": {"name": name, "labels": self.pods[name]}} if name in self.pods else None,
            lambda: self.synced,
            lambda: self.overflow,
        )


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.pki = Pki(tmp_path)
        self.ledger_rig = LedgerRig(tmp_path)
        self.pods = FakePods()
        self.leader = True
        self.reasons: list[str] = []
        self.changes: list[UUID] = []
        self.now = 1000.0

    async def __aenter__(self) -> Harness:
        await self.ledger_rig.__aenter__()
        self.ledger = await self.ledger_rig.ledger(may_write=lambda: self.leader)
        cert, key = self.pki.issue("server", ip="127.0.0.1")
        self.settings = parse_settings(
            {
                "cluster_id": "test-eu1",
                "namespace": NS,
                "watch_namespaces": [NS],
                "sets": [
                    {
                        "gateway": {"namespace": NS, "name": "public"},
                        "data_plane": {"namespace": NS, "statefulset": "public-dp", "pod_labels": LABELS},
                        "listeners": [{"gateway_listener": "http", "address": "0.0.0.0:8080"}],
                    }
                ],
                "distributor": {"listen": {"address": "127.0.0.1:0"}, "certificate_file": str(cert), "private_key_file": str(key), "client_ca_file": str(self.pki.ca_file)},
            }
        )
        authorization = PodAuthorization(self.settings, self.pods.lookup, lambda set_id: True)
        self.metrics = self.ledger_rig.metrics
        self.dist = Distribution(
            self.settings, authorization, self.ledger, self.metrics,
            leading=lambda: self.leader, reasons=lambda: list(self.reasons), on_change=self.changes.append, clock=lambda: self.now,
        )  # fmt: skip
        self.core = make_core(self.settings, self.dist)
        await self.core.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.core.stop()
        await self.ledger_rig.__aexit__(*exc)

    def node(self, node_id: str) -> Node:
        return Node(self, node_id)


class Node:
    """A data-plane node's side of one stream."""

    def __init__(self, harness: Harness, node_id: str, caps: tuple[str, ...] = CAPS) -> None:
        self.node_id = node_id
        cert, key = harness.pki.issue(f"node-{node_id}", uri=f"zaaf://node/{node_id}")
        credentials = grpc.ssl_channel_credentials(
            root_certificates=harness.pki.ca_file.read_bytes(), private_key=key.read_bytes(), certificate_chain=cert.read_bytes()
        )
        self.channel = grpc.aio.secure_channel(f"127.0.0.1:{harness.core.port}", credentials)
        self.outgoing: asyncio.Queue[pb.NodeMessage] = asyncio.Queue()
        self.caps = caps
        self.call = rpc.ConfigurationServiceStub(self.channel).Connect(self._requests())

    async def _requests(self) -> AsyncIterator[pb.NodeMessage]:
        while True:
            yield await self.outgoing.get()

    def hello(self, active: Revision | None = None, *, set_id: UUID = SET, caps: tuple[str, ...] | None = None) -> None:
        message = pb.Hello(node_id=self.node_id, runtime_version="test", capabilities=list(caps or self.caps), supported_payload_formats=[PAYLOAD_FORMAT])
        if active is not None:
            message.active_revision.CopyFrom(revision(active, set_id))
        self.outgoing.put_nowait(pb.NodeMessage(hello=message))

    def ack(self, snap: pb.Snapshot) -> None:
        self.outgoing.put_nowait(pb.NodeMessage(apply_result=pb.ApplyResult(attempted_snapshot_id=snap.revision.snapshot_id, status=pb.APPLY_STATUS_ACK)))

    def nack(self, snap: pb.Snapshot, *codes: str, active: Revision | None = None) -> None:
        result = pb.ApplyResult(attempted_snapshot_id=snap.revision.snapshot_id, status=pb.APPLY_STATUS_NACK, errors=[pb.ApplyError(code=c) for c in codes])
        if active is not None:
            result.active_revision.CopyFrom(revision(active, SET))
        self.outgoing.put_nowait(pb.NodeMessage(apply_result=result))

    async def read(self, timeout: float = 20.0) -> pb.ControlMessage:
        message = await asyncio.wait_for(self.call.read(), timeout)
        assert message is not grpc.aio.EOF, "the stream ended"
        return message

    async def snapshot(self, timeout: float = 20.0) -> pb.Snapshot:
        while True:
            message = await self.read(timeout)
            if message.WhichOneof("payload") == "snapshot":
                return message.snapshot

    async def until_end(self, timeout: float = 20.0) -> tuple[list[int], tuple[grpc.StatusCode, str]]:
        """The generations of the snapshots that arrive before the stream ends, and how it ends."""
        generations: list[int] = []
        while True:
            try:
                message = await asyncio.wait_for(self.call.read(), timeout)
            except grpc.aio.AioRpcError as error:
                return generations, (error.code(), error.details() or "")
            assert message is not grpc.aio.EOF, "the stream ended without a status"
            if message.WhichOneof("payload") == "snapshot":
                generations.append(message.snapshot.revision.generation)

    async def end(self, timeout: float = 20.0) -> tuple[grpc.StatusCode, str]:
        while True:
            try:
                message = await asyncio.wait_for(self.call.read(), timeout)
            except grpc.aio.AioRpcError as error:
                return error.code(), error.details() or ""
            if message is grpc.aio.EOF:
                return await self.call.code(), await self.call.details()
            assert message.WhichOneof("payload") != "snapshot", "a snapshot arrived on a stream that should have ended"

    async def close(self) -> None:
        self.call.cancel()
        await self.channel.close()


def revision(rev: Revision, set_id: UUID) -> pb.Revision:
    return pb.Revision(
        source_id=f"kubernetes:{set_id}", epoch=str(rev.epoch), generation=rev.generation,
        snapshot_id=f"{set_id}/{rev.epoch}/{rev.generation}", payload_sha256=bytes.fromhex(rev.sha256),
    )  # fmt: skip


def run(coro: Any) -> Any:
    return asyncio.run(coro)


async def eventually(check: Any, timeout: float = 20.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        assert asyncio.get_running_loop().time() < deadline, "the condition did not become true"
        await asyncio.sleep(0.01)


def test_an_authorized_pod_connects_gets_contact_at_once_and_is_counted_only_after_its_ack(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            snap = snapshot(1)
            h.dist.install(snap, term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello()
            kinds = []
            received = None
            while received is None:
                message = await node.read()  # contact arrives without waiting for the 10 s heartbeat tick
                kinds.append(message.WhichOneof("payload"))
                received = message.snapshot if kinds[-1] == "snapshot" else None
            assert "heartbeat" in kinds or kinds == ["snapshot"]
            assert received.revision.source_id == f"kubernetes:{SET}" and received.max_stale_seconds == 60
            assert h.dist.report(SET).connected == 1 and h.dist.report(SET).current == 0  # sent is not applied
            node.ack(received)
            await eventually(lambda: h.dist.report(SET).current == 1)
            assert h.dist.highest_reported(SET) == Revision(snap.epoch, 1, snap.sha256.hex())
            await node.close()
            await eventually(lambda: h.dist.report(SET).connected == 0)
            assert SET in h.changes

    run(scenario())


def test_a_node_that_reports_the_current_revision_in_hello_counts_without_a_new_ack(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            snap = snapshot(2)
            h.dist.install(snap, term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello(Revision(snap.epoch, 2, snap.sha256.hex()))
            await eventually(lambda: h.dist.report(SET).current == 1)
            await node.close()

    run(scenario())


@pytest.mark.parametrize(
    ("pod", "node_id", "expected"),
    [
        (None, "public-dp-0", "node_not_registered"),  # no such pod
        ({"app": "other"}, "public-dp-0", "node_not_registered"),  # the labels do not match
        (LABELS, "public-dp-x", "node_not_registered"),  # not an ordinal
        (LABELS, "other-dp-0", "node_not_registered"),  # not a StatefulSet of any set
    ],
)
def test_a_node_that_is_not_a_live_pod_of_a_set_is_refused(tmp_path: Path, pod: dict[str, str] | None, node_id: str, expected: str) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            if pod is not None:
                h.pods.pods[node_id] = pod
            node = h.node(node_id)
            node.hello()
            assert await node.end() == (grpc.StatusCode.PERMISSION_DENIED, expected)
            await node.close()

    run(scenario())


def test_a_standby_and_an_unhealthy_source_refuse_every_node(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            h.leader = False
            standby = h.node("public-dp-0")
            standby.hello()
            assert await standby.end() == (grpc.StatusCode.UNAVAILABLE, "not_leader")
            h.leader = True
            h.reasons = ["ledger_unavailable"]
            sick = h.node("public-dp-0")
            sick.hello()
            assert await sick.end() == (grpc.StatusCode.UNAVAILABLE, "source_unhealthy")
            await standby.close()
            await sick.close()

    run(scenario())


def test_every_refused_stream_is_counted_by_its_code(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            h.leader = False
            standby = h.node("public-dp-0")
            standby.hello()
            assert await standby.end() == (grpc.StatusCode.UNAVAILABLE, "not_leader")
            h.leader = True
            stranger = h.node("other-dp-0")
            stranger.hello()
            assert await stranger.end() == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
            h.reasons = ["ledger_unavailable"]
            for _ in range(2):
                sick = h.node("public-dp-0")
                sick.hello()
                assert await sick.end() == (grpc.StatusCode.UNAVAILABLE, "source_unhealthy")
                await sick.close()
            text = h.metrics.render()
            assert 'gateway_controller_streams_refused_total{code="not_leader"} 1' in text
            assert 'gateway_controller_streams_refused_total{code="node_not_registered"} 1' in text
            assert 'gateway_controller_streams_refused_total{code="source_unhealthy"} 2' in text
            await standby.close()
            await stranger.close()

    run(scenario())


def test_the_first_heartbeat_comes_right_after_the_hello_not_after_the_heartbeat_period(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS  # no snapshot is installed: the heartbeat is the only message
            node = h.node("public-dp-0")
            node.hello()
            started = asyncio.get_running_loop().time()
            first = await node.read(timeout=sessions.HEARTBEAT_SECONDS / 2)
            assert first.WhichOneof("payload") == "heartbeat"
            assert asyncio.get_running_loop().time() - started < sessions.HEARTBEAT_SECONDS / 2
            await node.close()

    run(scenario())


def test_an_informer_in_overflow_answers_the_registry_with_a_status_not_a_refusal(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            h.pods.overflow = True
            node = h.node("public-dp-0")
            node.hello()
            assert await node.end() == (grpc.StatusCode.UNAVAILABLE, "source_unhealthy")
            await node.close()

    run(scenario())


def test_nothing_is_offered_while_the_replica_does_not_lead_or_the_source_is_unhealthy(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.leader = False
            assert not h.dist.install(snapshot(1), term=h.dist.term) and await h.dist.current(SET) is None
            h.leader = True
            h.reasons = ["lease_stale"]
            assert not h.dist.install(snapshot(2), term=h.dist.term) and await h.dist.current(SET) is None
            h.reasons = []
            assert h.dist.install(snapshot(3), term=h.dist.term) and (await h.dist.current(SET)) is not None

    run(scenario())


def test_the_core_does_not_write_an_offer_when_the_lease_is_lost_in_the_same_step_and_nobody_halts(tmp_path: Path) -> None:
    """The control case for `halt`: the core itself reads the gate before every offer, so even a host that
    never calls `halt` does not send an old leader's snapshot."""

    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            h.dist.install(snapshot(1), term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello()
            first = await node.snapshot()
            node.ack(first)
            await eventually(lambda: h.dist.report(SET).current == 1)
            h.dist.install(snapshot(2), term=h.dist.term)  # queued for the stream
            h.leader = False  # the Lease is lost in the same step, and nobody halts
            seen, ended = await node.until_end()
            assert ended == (grpc.StatusCode.UNAVAILABLE, "not_leader") and seen == [], "the old leader's snapshot never reached the node"
            await node.close()

    run(scenario())


def test_halt_takes_back_what_is_queued_even_when_the_gate_opens_again_and_closes_the_streams(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            h.dist.install(snapshot(1), term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello()
            first = await node.snapshot()
            node.ack(first)
            await eventually(lambda: h.dist.report(SET).current == 1)
            h.dist.install(snapshot(2), term=h.dist.term)  # offered to the stream, not yet written
            h.leader = False
            h.dist.halt("not_leader")  # the same synchronous step: no await between the offer and this
            h.leader = True  # and the Lease is back before the stream's loop runs: only `halt` stands in the way
            seen, ended = await node.until_end()
            assert ended == (grpc.StatusCode.UNAVAILABLE, "not_leader") and seen == []
            await node.close()

    run(scenario())


def test_close_set_takes_back_what_is_queued_for_the_set_and_ends_its_streams(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            h.dist.install(snapshot(1), term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello()
            first = await node.snapshot()
            node.ack(first)
            await eventually(lambda: h.dist.report(SET).current == 1)
            h.dist.install(snapshot(2), term=h.dist.term)  # offered to the stream, not yet written
            assert h.dist.close_set(SET) == 1  # the same synchronous step: no await between the offer and this
            seen, ended = await node.until_end()
            assert ended == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered") and seen == []
            assert h.dist.close_set(SET) == 0
            await node.close()

    run(scenario())


def test_halt_also_drops_a_waiting_snapshot_and_a_pending_retry(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            h.dist.install(snapshot(1), term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello()
            first = await node.snapshot()  # in flight: the node has not answered
            h.dist.install(snapshot(2), term=h.dist.term)  # waits behind it
            await eventually(lambda: h.dist.sessions.by_node["public-dp-0"].waiting is not None)
            session = h.dist.sessions.by_node["public-dp-0"]
            session.schedule_retry(snapshot(1), 0.0)
            h.dist.halt("source_unhealthy")
            assert session.waiting is None and session.retry is None and session.offered is None
            node.ack(first)  # an ACK arriving now must not release the waiting snapshot
            assert await node.end() == (grpc.StatusCode.UNAVAILABLE, "source_unhealthy")
            await node.close()

    run(scenario())


def test_a_pod_that_is_deleted_loses_its_stream_and_a_registered_one_keeps_it(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            node = h.node("public-dp-0")
            node.hello()
            await node.read()
            h.dist.recheck_nodes(h.core)
            await asyncio.sleep(0.3)
            assert h.dist.report(SET).connected == 1  # still registered: still connected
            del h.pods.pods["public-dp-0"]
            h.dist.recheck_nodes(h.core)
            assert await node.end() == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
            await node.close()

    run(scenario())


def test_a_node_without_the_capability_is_shown_incompatible_and_gets_no_snapshot(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            h.dist.install(snapshot(1, required=("routing", "managed", "kubernetes_source", "secret_bundle")), term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello(caps=("routing", "managed", "kubernetes_source"))
            await eventually(lambda: h.dist.report(SET).missing == ("secret_bundle",))
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(node.snapshot(), 0.4)
            await node.close()

    run(scenario())


def test_a_snapshot_with_a_bundle_goes_out_with_values_and_the_digest_the_node_recomputes(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            pins = (pin("s-aaa-crt", b"certificate-bytes"), pin("s-aaa-key", b"key-bytes"))
            h.dist.install(snapshot(1, pins=pins, required=("routing", "managed", "secret_bundle", "kubernetes_source")), term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello()
            received = await node.snapshot()
            assert {s.secret_id: bytes(s.value) for s in received.secrets} == {"s-aaa-crt": b"certificate-bytes", "s-aaa-key": b"key-bytes"}
            lines = [(s.secret_id, s.version, bytes(s.sha256)) for s in received.secrets]
            assert bytes(received.secrets_sha256) == secrets_sha256(lines)
            await node.close()

    run(scenario())


def test_a_pin_whose_value_does_not_match_its_digest_is_not_opened_and_the_error_has_no_value(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            good = pin("s-aaa-crt", b"certificate-bytes")
            bad = HeldPin(good.pin, good.media_type, b"tampered-SECRETVALUE")
            with pytest.raises(SecretOpenError) as caught:
                h.dist.open_value(SET, bad)
            text = repr(caught.value) + str(caught.value) + repr(caught.value.__dict__)
            assert "SECRETVALUE" not in text and "s-aaa-crt" in text
            assert h.dist.open_value(SET, good) == b"certificate-bytes"
            assert await h.dist.revoked(snapshot(1, pins=(good,))) == ()

    run(scenario())


def test_a_hello_ahead_of_the_ledger_is_the_first_recovery_trigger(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            await h.ledger.allocate(SET, Want(NS, "public", "u", HASH_A, "", 60))
            snap = snapshot(1)
            h.dist.install(snap, term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello(Revision(h.ledger.entry(SET).epoch + 50, 9, snap.sha256.hex()))  # type: ignore[union-attr]
            await eventually(lambda: 'ledger_behind_nodes_total{trigger="hello"} 1' in h.metrics.render())
            await node.close()

    run(scenario())


def test_a_stale_nack_of_the_current_snapshot_reports_the_nodes_revision_to_the_ledger(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            entry = await h.ledger.allocate(SET, Want(NS, "public", "u", HASH_A, "", 60))
            snap = snapshot(1, epoch=entry.epoch)
            h.dist.install(snap, term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello()
            received = await node.snapshot()
            node.nack(received, "EPOCH_STALE", active=Revision(entry.epoch + 100, 4, snap.sha256.hex()))
            await eventually(lambda: 'ledger_behind_nodes_total{trigger="nack"} 1' in h.metrics.render())
            assert h.dist.report(SET).nack == Nack(entry.epoch, 1, ("EPOCH_STALE",)) and h.dist.report(SET).nack.permanent  # type: ignore[union-attr]
            assert 'gateway_controller_apply_results_total{status="nack",code="EPOCH_STALE"} 1' in h.metrics.render()
            await node.close()

    run(scenario())


def test_a_nack_of_an_older_snapshot_is_no_trigger(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            entry = await h.ledger.allocate(SET, Want(NS, "public", "u", HASH_A, "", 60))
            h.dist.install(snapshot(1, epoch=entry.epoch), term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello()
            received = await node.snapshot()
            h.dist.install(snapshot(2, epoch=entry.epoch), term=h.dist.term)  # the current one moves on while the first is in flight
            node.nack(received, "GENERATION_STALE", active=Revision(entry.epoch, 9, "a" * 64))
            await eventually(lambda: h.dist.report(SET).connected == 1 and 'status="nack"' in h.metrics.render())
            assert "ledger_behind_nodes_total{" not in h.metrics.render().replace('ledger_behind_nodes_total{trigger="hello"} 0', "")
            await node.close()

    run(scenario())


def test_nacks_are_classified_for_the_programmed_condition() -> None:
    assert not Nack(1, 1, ("RELOAD_BUSY", "NOT_READY")).permanent
    # The set is the distributor core's, shared with the control plane: a key set on its way is temporary too,
    # although a document the controller writes declares no key sets, so a node of this source never sends it.
    assert {"RELOAD_BUSY", "PREPARE_TIMEOUT", "NOT_READY", "CREDENTIALS_PENDING"} == TEMPORARY_NACK_CODES
    for code in TEMPORARY_NACK_CODES:
        assert not Nack(1, 1, (code,)).permanent, code
    assert Nack(1, 1, ("RESTART_REQUIRED",)).restart_required and not Nack(1, 1, ("RESTART_REQUIRED",)).permanent
    assert Nack(1, 1, ("TLS_INVALID",)).permanent and Nack(1, 1, ("RELOAD_BUSY", "TLS_INVALID")).permanent
    assert not Nack(1, 1, ()).permanent


def test_a_second_stream_of_one_node_supersedes_the_first_and_is_counted(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            first = h.node("public-dp-0")
            first.hello()
            await first.read()
            second = h.node("public-dp-0")
            second.hello()
            await second.read()
            assert await first.end() == (grpc.StatusCode.ABORTED, "superseded")
            assert "gateway_controller_node_superseded_total 1" in h.metrics.render()
            assert h.dist.report(SET).connected == 1  # the closing of the old stream did not erase the new one
            await first.close()
            await second.close()

    run(scenario())


def test_the_ack_grace_is_thirty_seconds_after_the_replica_started_leading(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            assert not h.dist.in_grace()
            h.dist.start_leading()
            assert h.dist.in_grace()
            h.now += ACK_GRACE_SECONDS - 1
            assert h.dist.in_grace()
            h.now += 2
            assert not h.dist.in_grace()
            h.dist.forget_view()
            assert not h.dist.in_grace()

    run(scenario())


async def nothing_arrives(node: Node, seconds: float = 0.4) -> None:
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(node.snapshot(), seconds)


def test_a_snapshot_installed_after_the_lease_was_lost_is_not_served_in_the_next_term(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            assert h.dist.install(snapshot(1), term=h.dist.term)
            h.leader = False
            h.dist.halt("not_leader")
            h.dist.forget_view()
            assert not h.dist.install(snapshot(2), term=h.dist.term)  # a reconcile pass that finishes after the Lease is gone
            assert h.dist.installed(SET) is None and await h.dist.current(SET) is None
            h.leader = True  # the same replica leads again
            h.dist.start_leading()
            assert h.dist.installed(SET) is None and await h.dist.current(SET) is None
            node = h.node("public-dp-0")
            node.hello()
            await nothing_arrives(node)  # no old snapshot is served before the new term builds its own
            await node.close()

    run(scenario())


def test_a_snapshot_installed_while_the_ledger_is_not_loaded_is_not_stored(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.ledger.loaded = False
            assert not h.dist.install(snapshot(1), term=h.dist.term)
            h.ledger.loaded = True
            assert h.dist.installed(SET) is None and await h.dist.current(SET) is None

    run(scenario())


def test_a_pass_that_began_in_an_earlier_term_is_refused_even_when_the_lease_is_back(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            began = h.dist.term
            h.dist.halt("not_leader")
            h.dist.forget_view()  # the term ends; the Lease is regained before the pass finishes
            assert h.dist.term != began
            assert not h.dist.install(snapshot(1), term=began)
            assert h.dist.installed(SET) is None
            assert h.dist.install(snapshot(1), term=h.dist.term)  # a pass of the new term is accepted
            assert h.dist.installed(SET) is not None

    run(scenario())


def test_a_reconcile_pass_in_flight_while_the_lease_is_lost_and_regained_leaves_no_view(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            resume = asyncio.Event()
            started = asyncio.Event()
            outcome: list[bool] = []

            async def reconcile_pass() -> None:
                began = h.dist.term  # read before the first await, as the service does
                started.set()
                await resume.wait()  # the ledger allocation or a Secret read
                outcome.append(h.dist.install(snapshot(7), term=began))

            task = asyncio.create_task(reconcile_pass())
            await started.wait()
            h.leader = False  # the Lease is lost while the pass waits
            h.dist.halt("not_leader")
            h.dist.forget_view()
            await asyncio.sleep(0)
            h.leader = True  # and regained before the pass resumes
            h.dist.start_leading()
            resume.set()
            await task
            assert outcome == [False]
            assert h.dist.installed(SET) is None and await h.dist.current(SET) is None
            node = h.node("public-dp-0")
            node.hello()
            await nothing_arrives(node)
            await node.close()

    run(scenario())


def test_a_reconcile_pass_in_flight_while_the_lease_is_lost_in_the_same_term_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            resume = asyncio.Event()
            outcome: list[bool] = []

            async def reconcile_pass() -> None:
                began = h.dist.term
                await resume.wait()
                outcome.append(h.dist.install(snapshot(7), term=began))

            task = asyncio.create_task(reconcile_pass())
            await asyncio.sleep(0)
            h.leader = False  # the term has not ended (no `forget_view`), but the Lease is not held
            h.dist.halt("not_leader")
            resume.set()
            await task
            assert outcome == [False] and h.dist.installed(SET) is None
            h.leader = True
            assert await h.dist.current(SET) is None

    run(scenario())


def test_install_without_a_term_is_a_type_error(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            with pytest.raises(TypeError):
                h.dist.install(snapshot(1))  # type: ignore[call-arg]

    run(scenario())


def test_a_halt_while_a_pass_is_in_flight_does_not_make_the_pass_send_to_the_closed_streams(tmp_path: Path) -> None:
    """A halt or a gate change inside one term: the pass still stores its view (the term is the same), but a
    stream that `halt` closed is not offered anything, and the next stream gets the view only through the gate."""

    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            h.dist.install(snapshot(1), term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello()
            first = await node.snapshot()
            node.ack(first)
            await eventually(lambda: h.dist.report(SET).current == 1)
            resume = asyncio.Event()
            outcome: list[bool] = []

            async def reconcile_pass() -> None:
                began = h.dist.term
                await resume.wait()
                outcome.append(h.dist.install(snapshot(2), term=began))

            task = asyncio.create_task(reconcile_pass())
            await asyncio.sleep(0)
            h.reasons = ["ledger_unavailable"]  # the source turns unhealthy while the pass waits
            h.dist.halt("source_unhealthy")
            resume.set()
            await task
            assert outcome == [False]  # stored for this term but not offered
            seen, ended = await node.until_end()
            assert seen == [] and ended == (grpc.StatusCode.UNAVAILABLE, "source_unhealthy")
            h.reasons = []
            assert (await h.dist.current(SET)) is not None  # the healthy source serves it again
            await node.close()

    run(scenario())


# -- what a node's NACK may put into memory and into status text --------------------------------------------------


def nack_errors(*codes: str) -> list[Any]:
    return [SimpleNamespace(code=code) for code in codes]


def test_bounded_codes_keep_known_codes_in_order_and_merge_duplicates() -> None:
    assert bounded_codes(["TLS_INVALID", "RELOAD_BUSY", "TLS_INVALID"]) == ("TLS_INVALID", "RELOAD_BUSY")
    assert bounded_codes([]) == ()


def test_too_many_distinct_codes_are_cut_and_the_cut_is_not_taken_for_temporary() -> None:
    many = [f"CODE_{i}" for i in range(1000)]
    kept = bounded_codes(many)
    assert len(kept) == MAX_NACK_CODES and kept[-1] == UNKNOWN_CODE and kept[0] == "CODE_0"
    # temporary codes first and a permanent one behind a flood of them: the result still counts as permanent
    flood = ["RELOAD_BUSY", "PREPARE_TIMEOUT", "NOT_READY"] + [f"T_{i}" for i in range(50)] + ["TLS_INVALID"]
    assert Nack(1, 1, bounded_codes(flood)).permanent
    assert len(bounded_codes(["RELOAD_BUSY"] * 100_000)) == 1


def test_an_over_long_code_and_unsafe_characters_become_unknown() -> None:
    assert bounded_codes(["A" * 64]) == ("A" * 64,)
    assert bounded_codes(["A" * 65]) == (UNKNOWN_CODE,)
    assert bounded_codes(["A" * 200_000]) == (UNKNOWN_CODE,)
    unsafe = ["tls_invalid", "TLS INVALID", "TLS_INVALID\n", "\nTLS_INVALID", "TLS\x1b[31m", "TLS\x00", "TLS\u202e", "{{secret}}", "", "1ABC", "ÄBC", "A\r\nB: injected"]
    for code in unsafe:
        assert bounded_codes([code]) == (UNKNOWN_CODE,), repr(code)
    assert all(CODE_RE.fullmatch(code) for code in bounded_codes(unsafe + ["RELOAD_BUSY"]))


def test_a_node_that_floods_nack_codes_leaves_only_a_few_safe_ones_in_the_report_and_the_metrics(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            entry = await h.ledger.allocate(SET, Want(NS, "public", "u", HASH_A, "", 60))
            h.dist.install(snapshot(1, epoch=entry.epoch), term=h.dist.term)
            node = h.node("public-dp-0")
            node.hello()
            received = await node.snapshot()
            hostile = [f"CODE_{i}" for i in range(2000)] + ["X" * 100_000, "bad\ncode\x1b[0m", "\ufffd"]
            node.nack(received, *hostile)
            await eventually(lambda: h.dist.report(SET).nack is not None)
            nack = h.dist.report(SET).nack
            assert nack is not None and len(nack.codes) <= MAX_NACK_CODES
            assert all(CODE_RE.fullmatch(code) for code in nack.codes) and nack.permanent
            text = h.metrics.render()
            assert "bad" not in text and "XXXX" not in text and "\x1b" not in text
            await node.close()

    run(scenario())


# -- the gate, as seen by the host interfaces ---------------------------------------------------------------------


def stub_session(node_id: str = "public-dp-0") -> Any:
    return SimpleNamespace(node_id=node_id, set_id=SET)


async def refusal_code(call: Any) -> str:
    with pytest.raises(SourceError) as caught:
        await call
    return caught.value.code


def test_accepted_and_result_refuse_with_the_code_that_says_why(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            session = stub_session()
            ack = pb.ApplyResult(status=pb.APPLY_STATUS_ACK)
            # a standby
            h.leader = False
            assert await refusal_code(h.dist.accepted(session)) == "not_leader"
            assert await refusal_code(h.dist.result(session, snapshot(1), ack)) == "not_leader"
            # the Lease is held and the source is unhealthy
            h.leader = True
            h.reasons = ["lease_stale"]
            assert await refusal_code(h.dist.accepted(session)) == "source_unhealthy"
            assert await refusal_code(h.dist.result(session, snapshot(1), ack)) == "source_unhealthy"
            # not leading wins over unhealthy: the code names the first thing that is wrong
            h.leader = False
            assert await refusal_code(h.dist.accepted(session)) == "not_leader"
            assert await refusal_code(h.dist.result(session, snapshot(1), ack)) == "not_leader"

    run(scenario())


def test_a_ledger_that_is_not_loaded_closes_the_gate_as_not_leader(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            assert h.leader and h.ledger.loaded and h.dist.serving()
            h.ledger.loaded = False
            assert not h.dist.serving()  # the Lease is held, the ledger is not loaded
            assert await refusal_code(h.dist.accepted(stub_session())) == "not_leader"
            assert await refusal_code(h.dist.result(stub_session(), snapshot(1), pb.ApplyResult())) == "not_leader"
            h.ledger.loaded = True
            h.leader = False
            assert not h.dist.serving()
            h.leader = True
            assert h.dist.serving()

    run(scenario())


def test_a_pod_informer_in_overflow_refuses_accept_and_registration_with_source_unhealthy(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            assert await h.dist.registered_set("public-dp-0") == SET
            h.pods.overflow = True
            assert await refusal_code(h.dist.registered_set("public-dp-0")) == "source_unhealthy"
            assert await refusal_code(h.dist.accepted(stub_session())) == "source_unhealthy"

    run(scenario())


def test_a_pod_informer_in_overflow_revokes_no_open_stream_and_the_next_check_after_recovery_does(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Harness(tmp_path) as h:
            h.pods.pods["public-dp-0"] = LABELS
            node = h.node("public-dp-0")
            node.hello()
            await node.read()
            await eventually(lambda: h.dist.report(SET).connected == 1)
            h.pods.overflow = True
            del h.pods.pods["public-dp-0"]  # the pod is gone, but the informer cannot be trusted
            h.dist.recheck_nodes(h.core)
            await asyncio.sleep(0.3)  # long enough for a revocation to have closed the stream
            assert "public-dp-0" in h.dist.sessions.by_node and h.dist.report(SET).connected == 1  # still open
            h.pods.overflow = False  # the informer is trustworthy again
            h.dist.recheck_nodes(h.core)
            assert await node.end() == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
            await node.close()

    run(scenario())


def informer(name: str = "gateways", *, synced: bool = True, ever: bool = True, failure: str | None = None, overflow: bool = False, away: float = 0.0) -> Any:
    return SimpleNamespace(name=name, synced=synced, ever_synced=ever, failure=failure, overflow=overflow, unsynced_for=lambda: away)


def reasons(**changes: Any) -> list[str]:
    base: dict[str, Any] = {"leading": True, "lease_age": 3.0, "informers": [informer()], "ledger_ok": True, "validator_ok": True}
    base.update(changes)
    return source_reasons(**base)


def test_source_health_is_the_conjunction_of_the_designed_conditions() -> None:
    assert reasons() == []
    assert reasons(leading=False) == ["not_leading"]
    assert reasons(lease_age=15.0) == [] and reasons(lease_age=15.1) == ["lease_stale"]
    assert reasons(informers=[informer(synced=False, away=14.0)]) == []  # a quick relist does not flip it
    assert reasons(informers=[informer(synced=False, away=16.0)]) == ["informers_not_synced"]
    assert reasons(informers=[informer(synced=False, ever=False)]) == ["informers_not_synced"]
    assert reasons(informers=[informer(failure="crd_missing")]) == ["crd_missing"]
    assert reasons(informers=[informer(failure="rbac_denied")]) == ["api_unreachable"]
    assert reasons(informers=[informer("pods", overflow=True)]) == ["informer_overflow"]
    assert reasons(informers=[informer("gateways", overflow=True)]) == []  # overflow of own-class Gateways is LimitExceeded, not health
    assert reasons(ledger_ok=False) == ["ledger_unavailable"] and reasons(validator_ok=False) == ["validator_unavailable"]
    assert reasons(config_valid=False) == ["config_invalid"]
    assert reasons(leading=False, ledger_ok=False, lease_age=99.0) == ["lease_stale", "ledger_unavailable", "not_leading"]
