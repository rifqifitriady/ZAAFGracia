"""The distributor (C2 spec §5, §7) with an in-process server, real PostgreSQL 17 and fake nodes."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import grpc
import psycopg
import pytest
from conftest import RunningDistributor, execute, insert_set, publish_document, register_node, restore_losing, rows
from fake_node import FakeNode, apply_result, heartbeat, hello
from pki import TestCa

from gateway_control.distributor import outbox_consumer, plan_cache
from gateway_control.problems import Problem
from gateway_control.store.drafts import canonical_bytes

from gateway_distributor import sessions
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb

Start = Callable[..., RunningDistributor]
Connect = Callable[..., FakeNode]
DOCUMENT: dict[str, Any] = {"apiVersion": "gateway.example.org/v1alpha1", "kind": "GatewayConfig", "spec": {"routes": []}}


def doc(n: int) -> dict[str, Any]:
    return {**DOCUMENT, "metadata": {"name": f"gen-{n}"}}


@pytest.fixture
def payments(database: str) -> str:
    set_id = insert_set(database, "payments")
    register_node(database, "edge-1", set_id)
    return set_id


# --- units ---------------------------------------------------------------------------------------


def test_reported_revisions_parse_strictly() -> None:
    assert sessions.parse_epoch("12") == 12
    assert [sessions.parse_epoch(t) for t in ("", "0", "01", "-1", "9223372036854775808", "１")] == [None] * 6
    mine, other = UUID(int=1), UUID(int=2)
    good = pb.Revision(snapshot_id=f"{mine}/2/3", epoch="2", generation=3, payload_sha256=b"x" * 32)
    assert sessions.revision_of(good, mine) == (2, 3, b"x" * 32)
    nothing = (None, None, None)
    assert sessions.revision_of(pb.Revision(snapshot_id=f"{mine}/2/3", epoch="2", generation=3, payload_sha256=b"x"), mine) == nothing
    # Only a revision of the node's own set counts: another set's, or no set prefix.
    for snapshot_id in (f"{other}/2/3", f"{mine}x/2/3", str(mine), "s/2/3", ""):
        assert sessions.revision_of(pb.Revision(snapshot_id=snapshot_id, epoch="2", generation=3, payload_sha256=b"x" * 32), mine) == nothing


# --- refusals (spec §5.2) ------------------------------------------------------------------------


def test_certificates_outside_the_ca_or_validity_fail_the_handshake(
    start_distributor: Start, connect_node: Connect, payments: str, tmp_path: Path
) -> None:
    running = start_distributor()
    now = dt.datetime.now(dt.UTC)
    stranger = TestCa(tmp_path, name="untrusted CA")
    for node in (
        connect_node(running, ca=stranger),
        connect_node(running, not_before=now - dt.timedelta(days=2), not_after=now - dt.timedelta(days=1)),
        connect_node(running, not_before=now + dt.timedelta(days=1), not_after=now + dt.timedelta(days=2)),
    ):
        assert node.ended()[0] == grpc.StatusCode.UNAVAILABLE
    assert rows(running.distributor.settings.dsn, "SELECT count(*) FROM node_status") == [(0,)]


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ({"uris": []}, (grpc.StatusCode.UNAUTHENTICATED, "identity_invalid")),
        ({"uris": ["zaaf://node/edge-1", "zaaf://node/edge-2"]}, (grpc.StatusCode.UNAUTHENTICATED, "identity_invalid")),
        ({"node_id": "edge-9"}, (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")),
        ({"first": heartbeat(1)}, (grpc.StatusCode.INVALID_ARGUMENT, "hello_required")),
        ({"first": hello("edge-2")}, (grpc.StatusCode.PERMISSION_DENIED, "node_id_mismatch")),
    ],
)
def test_refusals_end_the_rpc_with_the_spec_status(
    start_distributor: Start, connect_node: Connect, payments: str, setup: dict[str, Any], expected: tuple[grpc.StatusCode, str]
) -> None:
    running = start_distributor()
    assert connect_node(running, **setup).ended() == expected


def test_a_missing_hello_times_out(start_distributor: Start, connect_node: Connect, payments: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions, "HELLO_TIMEOUT_SECONDS", 0.5)
    running = start_distributor()
    assert connect_node(running, first=None).ended() == (grpc.StatusCode.INVALID_ARGUMENT, "hello_timeout")


def test_a_second_hello_and_too_many_streams_are_refused(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_node(database, "edge-2", payments)
    monkeypatch.setattr(sessions, "MAX_STREAMS", 1)
    running = start_distributor()
    first = connect_node(running, "edge-1")
    running.wait_open("edge-1")
    assert connect_node(running, "edge-2").ended() == (grpc.StatusCode.RESOURCE_EXHAUSTED, "too_many_streams")
    first.send(hello("edge-1"))
    assert first.ended() == (grpc.StatusCode.INVALID_ARGUMENT, "unexpected_hello")


def test_a_newer_stream_supersedes_the_older_one(start_distributor: Start, connect_node: Connect, payments: str) -> None:
    running = start_distributor()
    publish_document(running.distributor.settings.dsn, payments, doc(1))
    older = connect_node(running)
    older.snapshot()
    newer = connect_node(running)
    assert newer.snapshot().revision.generation == 1
    assert older.ended() == (grpc.StatusCode.ABORTED, "superseded")


# --- snapshots and results -----------------------------------------------------------------------


def test_a_new_stream_gets_the_newest_snapshot_and_the_status_follows(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, test_ca: TestCa
) -> None:
    publish_document(database, payments, doc(1))
    publish_document(database, payments, doc(2))
    running = start_distributor()
    other = insert_set(database, "orders")
    node = connect_node(running, deployment_set_id=other)  # Hello's set id is never read
    snapshot = node.snapshot()
    data = canonical_bytes(doc(2))
    assert snapshot.deployment_set_id == payments
    assert (snapshot.revision.source_id, snapshot.revision.epoch, snapshot.revision.generation) == (f"control-plane:{payments}", "1", 2)
    assert snapshot.revision.snapshot_id == f"{payments}/1/2"
    assert snapshot.revision.payload_sha256 == hashlib.sha256(data).digest()
    assert snapshot.runtime_config_json == data
    assert snapshot.payload_format == "gateway.example.org/v1alpha1+json"
    assert list(snapshot.required_capabilities) == ["routing", "managed"]
    assert (list(snapshot.secrets), snapshot.max_stale_seconds, snapshot.minimum_runtime_version) == ([], 0, "")
    [(connected, version, sent, compat)] = rows(
        database, "SELECT connected, runtime_version, last_sent_generation, compatibility FROM node_status WHERE node_id = 'edge-1'"
    )
    assert (connected, version, sent, compat) == (True, "0.2.0", 2, "compatible")
    node.send(apply_result("edge-1", snapshot, ack=False, errors=(pb.ApplyError(code="RESTART_REQUIRED", pointer="/spec/listeners/0/address", message="restart"),)))
    deadline = time.monotonic() + 5
    while rows(database, "SELECT last_result FROM node_status WHERE node_id = 'edge-1'") != [("nack",)]:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    [(errors, active)] = rows(database, "SELECT last_errors, active_generation FROM node_status WHERE node_id = 'edge-1'")
    assert (errors, active) == ([{"code": "RESTART_REQUIRED", "pointer": "/spec/listeners/0/address", "message": "restart"}], None)


def test_a_set_without_a_revision_gets_heartbeats_only(
    start_distributor: Start, connect_node: Connect, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions, "HEARTBEAT_SECONDS", 0.2)
    running = start_distributor()
    node = connect_node(running)
    message = node.recv()
    assert message is not None and message.heartbeat.sequence == 1
    node.no_snapshot(1.0)


def test_one_snapshot_in_flight_and_only_the_newest_waiting_one_is_sent(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    publish_document(database, payments, doc(1))
    running = start_distributor()
    node = connect_node(running)
    first = node.snapshot()
    for n in range(2, 7):
        publish_document(database, payments, doc(n))
    node.no_snapshot(1.5)
    node.send(apply_result("edge-1", first))
    assert node.snapshot().revision.generation == 6
    node.no_snapshot(1.0)


def test_a_result_for_another_snapshot_is_ignored_and_no_result_times_out(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions, "APPLY_TIMEOUT_SECONDS", 1.5)
    publish_document(database, payments, doc(1))
    running = start_distributor()
    node = connect_node(running)
    snapshot = node.snapshot()
    other = pb.Snapshot()
    other.CopyFrom(snapshot)
    other.revision.snapshot_id = f"{payments}/1/99"
    node.send(apply_result("edge-1", other))
    assert node.ended() == (grpc.StatusCode.DEADLINE_EXCEEDED, "apply_timeout")


def test_silence_ends_the_stream_and_heartbeats_keep_it(
    start_distributor: Start, connect_node: Connect, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions, "IDLE_TIMEOUT_SECONDS", 1.0)
    running = start_distributor()
    node = connect_node(running)
    for sequence in range(1, 6):  # 2 s of heartbeats every 0.4 s keep a 1 s idle timer from firing
        node.send(heartbeat(sequence))
        time.sleep(0.4)
    assert node.call.is_active()
    assert node.ended(timeout=5) == (grpc.StatusCode.UNAVAILABLE, "heartbeat_timeout")


def test_deleting_the_registration_closes_the_stream_within_two_seconds(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    running = start_distributor()
    node = connect_node(running)
    running.wait_open("edge-1")
    started = time.monotonic()
    execute(database, "DELETE FROM node_identities WHERE node_id = 'edge-1'")
    assert node.ended(timeout=5) == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
    assert time.monotonic() - started <= 2.0


def test_the_stream_closes_when_the_certificate_expires(start_distributor: Start, connect_node: Connect, payments: str) -> None:
    running = start_distributor()
    node = connect_node(running, not_after=dt.datetime.now(dt.UTC) + dt.timedelta(seconds=3))
    assert node.ended(timeout=15) == (grpc.StatusCode.UNAUTHENTICATED, "certificate_expired")


def test_shutdown_closes_streams_as_unavailable(start_distributor: Start, connect_node: Connect, payments: str) -> None:
    running = start_distributor()
    node = connect_node(running)
    running.wait_open("edge-1")
    running.stop()
    assert node.ended() == (grpc.StatusCode.UNAVAILABLE, "shutting_down")


# --- fan-out (spec §7.3, §7.4) ------------------------------------------------------------------


@pytest.mark.parametrize(("listen", "bound"), [(True, 2.0), (False, 7.0)])
def test_publish_reaches_every_idle_node_within_the_bound(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, listen: bool, bound: float
) -> None:
    for node_id in ("edge-2", "edge-3"):
        register_node(database, node_id, payments)
    running = start_distributor(listen=listen)
    nodes = [connect_node(running, node_id) for node_id in ("edge-1", "edge-2", "edge-3")]
    for node in nodes:
        node.no_snapshot(0.5)
    committed = time.monotonic()
    publish_document(database, payments, doc(1))
    for node in nodes:
        assert node.snapshot(timeout=bound + 1).revision.generation == 1
        assert time.monotonic() - committed <= bound


def test_a_fence_resends_the_same_generation_with_the_new_epoch(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    publish_document(database, payments, doc(1))
    running = start_distributor()
    node = connect_node(running)
    node.send(apply_result("edge-1", node.snapshot()))
    execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (payments,))
    execute(database, "SELECT pg_notify('gateway_control_outbox', %s)", (payments,))
    fenced = node.snapshot()
    assert (fenced.revision.epoch, fenced.revision.generation) == ("2", 1)
    assert fenced.revision.snapshot_id == f"{payments}/2/1"


def test_an_incompatible_node_gets_nothing_and_is_marked(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    running = start_distributor()
    node = connect_node(running, capabilities=("routing", "managed", "reload"))
    node.no_snapshot(0.5)
    publish_document(database, payments, {**DOCUMENT, "spec": {"plugins": [{"id": "p"}]}})
    node.no_snapshot(2.0)
    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
        ("incompatible", ["lua_plugins"])
    ]


def test_a_node_without_upstream_health_is_incompatible_with_a_backend_health_block(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    """E3 merge note 6: a node from before E3 is not sent a document whose backend has `health`."""
    running = start_distributor()
    pre_e3 = tuple(c for c in fake_gatewayd_capabilities() if c != "upstream_health")
    node = connect_node(running, capabilities=pre_e3)
    publish_document(database, payments, {**DOCUMENT, "spec": {"backends": [{"id": "b", "health": {"passive": {}}}]}})
    node.no_snapshot(2.0)
    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
        ("incompatible", ["upstream_health"])
    ]


def test_a_staleness_limit_is_sent_and_requires_managed_staleness(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    """C3 §8: `max_stale_seconds` is the revision's limit; a node without `managed_staleness` is
    shown incompatible instead of being sent a limit it would ignore."""
    publish_document(database, payments, doc(1), max_stale_seconds=1800)
    register_node(database, "edge-2", payments)
    running = start_distributor()
    node = connect_node(running, capabilities=fake_gatewayd_capabilities())
    snapshot = node.snapshot()
    assert (snapshot.max_stale_seconds, list(snapshot.required_capabilities)) == (1800, ["routing", "managed", "managed_staleness"])
    older = connect_node(
        running, "edge-2", capabilities=tuple(c for c in fake_gatewayd_capabilities() if c != "managed_staleness")
    )
    older.no_snapshot(1.0)
    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-2'") == [
        ("incompatible", ["managed_staleness"])
    ]


EDGE_DOCUMENTS = {
    "client_ip": {"listeners": [{"id": "l", "client_ip": {"trusted_proxies": ["10.0.0.0/8"]}}]},
    "ip_access": {"policies": [{"id": "p", "kind": "ip_access", "allow": ["10.0.0.0/8"]}]},
    "cors": {"policies": [{"id": "p", "kind": "cors", "allow_origins": ["*"], "allow_methods": ["GET"]}]},
    "route_filters": {"routes": [{"id": "r", "filters": [{"type": "url_rewrite", "hostname": "orders.internal"}]}]},
    "response_cache": {"policies": [{"id": "c", "kind": "response_cache"}]},
}


@pytest.mark.parametrize("name", list(EDGE_DOCUMENTS))
def test_a_node_without_an_edge_capability_is_incompatible_with_a_document_that_uses_it(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, name: str
) -> None:
    """E1a (spec §8.3): a node from before E1a is shown incompatible instead of NACKing the parse."""
    running = start_distributor()
    node = connect_node(running, capabilities=tuple(c for c in fake_gatewayd_capabilities() if c != name))
    publish_document(database, payments, {**DOCUMENT, "spec": EDGE_DOCUMENTS[name]})
    node.no_snapshot(2.0)
    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
        ("incompatible", [name])
    ]


def test_a_node_without_the_response_cache_is_incompatible_with_a_document_that_only_has_the_store(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    """The store object alone (no cache policy) needs `response_cache` too."""
    running = start_distributor()
    node = connect_node(running, capabilities=tuple(c for c in fake_gatewayd_capabilities() if c != "response_cache"))
    publish_document(database, payments, {**DOCUMENT, "spec": {"response_cache_store": {}}})
    node.no_snapshot(2.0)
    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
        ("incompatible", ["response_cache"])
    ]


@pytest.mark.parametrize("name", list(EDGE_DOCUMENTS))
def test_a_node_without_an_edge_capability_still_gets_a_document_that_does_not_use_it(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, name: str
) -> None:
    running = start_distributor()
    node = connect_node(running, capabilities=tuple(c for c in fake_gatewayd_capabilities() if c != name))
    publish_document(database, payments, doc(1))
    assert node.snapshot().revision.generation == 1
    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
        ("compatible", [])
    ]


def test_a_node_without_python_plugins_is_incompatible_with_a_python_document(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    """A node that does not list `python_plugins` (an older node) is shown incompatible with a document
    that has a Python entry or a plugin server, never NACKed at parse time."""
    running = start_distributor()
    node = connect_node(running, capabilities=tuple(c for c in fake_gatewayd_capabilities() if c != "python_plugins"))
    assert "python_plugins" in fake_gatewayd_capabilities()
    spec = {
        "plugins": [{"id": "p", "kind": "python", "server": "s", "plugin": "x", "config": {}, "owned_headers": ["x-a"]}],
        "plugin_servers": [{"id": "s", "socket_path": "/run/gateway-plugin/s.sock"}],
    }
    publish_document(database, payments, {**DOCUMENT, "spec": spec})
    node.no_snapshot(2.0)
    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
        ("incompatible", ["python_plugins"])
    ]


def test_a_node_with_python_plugins_gets_a_python_document_that_needs_no_lua(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    running = start_distributor()
    node = connect_node(running, capabilities=fake_gatewayd_capabilities())
    spec = {"plugins": [{"id": "p", "kind": "python"}], "plugin_servers": [{"id": "s"}]}
    publish_document(database, payments, {**DOCUMENT, "spec": spec})
    assert list(node.snapshot().required_capabilities) == ["routing", "managed", "python_plugins"]
    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
        ("compatible", [])
    ]


def test_a_mixed_fleet_sends_a_cors_document_only_to_the_nodes_that_know_cors(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    """Spec §11.6: the node lacking `cors` is marked incompatible while the current node gets the snapshot."""
    register_node(database, "edge-2", payments)
    running = start_distributor()
    old = connect_node(running, "edge-1", capabilities=tuple(c for c in fake_gatewayd_capabilities() if c != "cors"))
    current = connect_node(running, "edge-2")
    publish_document(database, payments, {**DOCUMENT, "spec": EDGE_DOCUMENTS["cors"]})
    snapshot = current.snapshot()
    assert list(snapshot.required_capabilities) == ["routing", "managed", "cors"]
    old.no_snapshot(2.0)
    assert rows(
        database, "SELECT node_id, compatibility, missing_capabilities FROM node_status ORDER BY node_id"
    ) == [("edge-1", "incompatible", ["cors"]), ("edge-2", "compatible", [])]


def test_health_reports_live_and_ready(start_distributor: Start) -> None:
    running = start_distributor()

    def get(path: str) -> tuple[int, dict[str, Any]]:
        with socket.create_connection(("127.0.0.1", running.distributor.health_port), timeout=5) as sock:
            sock.sendall(f"GET {path} HTTP/1.1\r\nhost: x\r\n\r\n".encode())
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(body)

    assert get("/health/live") == (200, {"status": "live"})
    assert get("/health/ready") == (200, {"status": "ready"})
    assert get("/nope")[0] == 404


def test_logs_never_carry_the_payload_or_a_key(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, capsys: pytest.CaptureFixture[str]
) -> None:
    canary = "c2-canary-7f3a9e"
    publish_document(database, payments, {**DOCUMENT, "metadata": {"name": canary}})
    running = start_distributor()
    node = connect_node(running)
    snapshot = node.snapshot()
    node.send(apply_result("edge-1", snapshot, ack=False, errors=(pb.ApplyError(code="X", pointer="/p", message=f"msg-{canary}"),)))
    err = ""

    def logged() -> bool:
        nonlocal err
        err += capsys.readouterr().err
        return '"event":"apply_result"' in err

    wait_until(logged)
    assert '"event":"snapshot_sent"' in err
    assert canary not in err and "PRIVATE KEY" not in err and running.distributor.settings.dsn not in err
    assert outbox_consumer.POLL_SECONDS == 5.0 and sessions.APPLY_TIMEOUT_SECONDS == 120.0


# --- beyond the brief: concurrency, cleanup, status rows, robustness -----------------------------


def wait_until(check: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


def test_a_superseded_stream_never_marks_the_newer_one_disconnected(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    running = start_distributor()
    older = connect_node(running)
    running.wait_open("edge-1")
    for _ in range(5):
        newer = connect_node(running)
        assert older.ended() == (grpc.StatusCode.ABORTED, "superseded")
        wait_until(lambda: not running.distributor._streams or len(running.distributor._streams) == 1)
        time.sleep(0.2)
        assert rows(database, "SELECT connected FROM node_status WHERE node_id = 'edge-1'") == [(True,)]
        assert newer.call.is_active() and set(running.distributor.sessions.by_node) == {"edge-1"}
        older = newer


def test_a_closed_stream_leaves_no_task_session_or_connected_row(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    publish_document(database, payments, doc(1))
    running = start_distributor()
    time.sleep(0.3)
    baseline = running.tasks()
    node = connect_node(running)
    node.snapshot()
    node.close()
    wait_until(lambda: not running.distributor.sessions.by_node and not running.distributor._streams)
    wait_until(lambda: running.tasks() <= baseline)
    [(connected, disconnected)] = rows(database, "SELECT connected, disconnected_at FROM node_status WHERE node_id = 'edge-1'")
    assert connected is False and disconnected is not None


def test_hello_ack_and_heartbeats_fill_the_status_row(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway_control.distributor import status

    monkeypatch.setattr(status, "SEEN_FLUSH_SECONDS", 0.2)
    publish_document(database, payments, doc(1))
    running = start_distributor()
    reported = pb.Revision(
        source_id=f"control-plane:{payments}", epoch="3", generation=7, snapshot_id=f"{payments}/3/7", payload_sha256=b"r" * 32
    )
    node = connect_node(running, active=reported)
    snapshot = node.snapshot()
    assert rows(database, "SELECT reported_epoch, reported_generation, reported_sha256 FROM node_status") == [(3, 7, b"r" * 32)]
    node.send(apply_result("edge-1", snapshot))
    sha = hashlib.sha256(canonical_bytes(doc(1))).digest()
    query = """SELECT last_result, last_result_epoch, last_result_generation, last_errors, active_epoch, active_generation,
                      active_sha256, last_sent_epoch, last_sent_generation, compatibility FROM node_status"""
    wait_until(lambda: rows(database, query) == [("ack", 1, 1, [], 1, 1, sha, 1, 1, "compatible")])
    execute(database, "UPDATE node_status SET last_seen_at = '2000-01-01Z'")
    node.send(heartbeat(1))
    wait_until(lambda: rows(database, "SELECT last_seen_at > now() - interval '1 minute' FROM node_status") == [(True,)])


def test_a_revision_of_another_set_is_never_recorded_for_this_one(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    """A node moved from `orders` to `payments` reports `orders`' revision until it
    restarts. It must not raise `payments`' fence nor show as `payments`' active revision."""
    orders = insert_set(database, "orders")
    publish_document(database, payments, doc(1))
    running = start_distributor()
    old = pb.Revision(source_id=f"control-plane:{orders}", epoch="9", generation=4, snapshot_id=f"{orders}/9/4", payload_sha256=b"o" * 32)
    node = connect_node(running, active=old)
    snapshot = node.snapshot()
    query = "SELECT reported_epoch, reported_generation, reported_sha256, active_epoch, active_generation, active_sha256 FROM node_status"
    assert rows(database, query) == [(None,) * 6]
    refused = pb.ApplyResult(
        node_id="edge-1", attempted_snapshot_id=snapshot.revision.snapshot_id, status=pb.APPLY_STATUS_NACK,
        errors=[pb.ApplyError(code="SOURCE_CHANGED", pointer="/revision/source_id", message="m")],
    )
    refused.active_revision.CopyFrom(old)
    node.send(pb.NodeMessage(apply_result=refused))
    wait_until(lambda: rows(database, "SELECT last_result FROM node_status") == [("nack",)])
    assert rows(database, query) == [(None,) * 6]


def test_a_snapshot_is_never_sent_twice_on_one_stream(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    from uuid import UUID

    publish_document(database, payments, doc(1))
    running = start_distributor()
    node = connect_node(running)
    node.send(apply_result("edge-1", node.snapshot()))

    async def offer_again() -> None:
        running.distributor.sessions.offer(running.distributor.consumer.cache[UUID(payments)])

    running.call(offer_again())
    node.no_snapshot(1.0)
    publish_document(database, payments, doc(2))
    assert node.snapshot().revision.generation == 2


def test_an_incompatible_newest_generation_drops_the_waiting_one(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    publish_document(database, payments, doc(1))
    running = start_distributor()
    node = connect_node(running, capabilities=tuple(c for c in fake_gatewayd_capabilities() if c != "lua_plugins"))
    first = node.snapshot()
    publish_document(database, payments, doc(2))
    wait_until(lambda: running.distributor.sessions.by_node["edge-1"].waiting is not None)
    publish_document(database, payments, {**DOCUMENT, "spec": {"plugins": [{"id": "p"}]}})
    wait_until(lambda: rows(database, "SELECT compatibility FROM node_status") == [("incompatible",)])
    node.send(apply_result("edge-1", first))
    node.no_snapshot(1.0)


def fake_gatewayd_capabilities() -> tuple[str, ...]:
    from fake_node import GATEWAYD_CAPABILITIES

    return GATEWAYD_CAPABILITIES


def test_the_periodic_recheck_closes_a_stream_without_notifications(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway_control.distributor import server

    monkeypatch.setattr(server, "REGISTRY_RECHECK_SECONDS", 0.5)
    running = start_distributor(listen=False)
    node = connect_node(running)
    running.wait_open("edge-1")
    execute(database, "DELETE FROM node_identities WHERE node_id = 'edge-1'")
    assert node.ended(timeout=5) == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")


def test_a_node_moved_to_another_set_is_closed(start_distributor: Start, connect_node: Connect, database: str, payments: str) -> None:
    running = start_distributor()
    node = connect_node(running)
    running.wait_open("edge-1")
    other = insert_set(database, "orders")
    with psycopg.connect(database, autocommit=True) as conn, conn.transaction():
        conn.execute("DELETE FROM node_identities WHERE node_id = 'edge-1'")
        conn.execute(
            "INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('edge-1', %s, 't', 't')", (other,)
        )
    assert node.ended(timeout=5) == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")


def test_text_postgresql_cannot_store_is_replaced_not_fatal(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    publish_document(database, payments, doc(1))
    running = start_distributor()
    first = hello("edge-1")
    first.hello.runtime_version = "0.2\x00x"
    node = connect_node(running, first=first)
    snapshot = node.snapshot()
    node.send(apply_result("edge-1", snapshot, ack=False, errors=(pb.ApplyError(code="A\x00B", pointer="/p", message="m\x00"),)))
    wait_until(lambda: rows(database, "SELECT last_result FROM node_status") == [("nack",)])
    assert rows(database, "SELECT runtime_version, last_errors FROM node_status") == [
        ("0.2�x", [{"code": "A�B", "pointer": "/p", "message": "m�"}])
    ]
    assert node.call.is_active()


def test_shutdown_does_not_wait_for_a_stream_without_hello(start_distributor: Start, connect_node: Connect, payments: str) -> None:
    running = start_distributor()
    node = connect_node(running, first=None)
    time.sleep(0.3)
    started = time.monotonic()
    running.stop()
    assert time.monotonic() - started < 5
    assert node.ended()[0] != grpc.StatusCode.OK


def test_health_reports_the_database_and_refuses_other_methods(start_distributor: Start) -> None:
    running = start_distributor()

    async def down() -> bool:
        return False

    running.distributor.db.ping = down  # type: ignore[method-assign]

    def request(method: str, path: str) -> tuple[int, dict[str, Any]]:
        with socket.create_connection(("127.0.0.1", running.distributor.health_port), timeout=5) as sock:
            sock.sendall(f"{method} {path} HTTP/1.1\r\nhost: x\r\n\r\n".encode())
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(body)

    assert request("GET", "/health/ready") == (503, {"status": "not_ready", "reasons": ["database_unavailable"]})
    assert request("POST", "/health/live")[0] == 405
    assert request("GET", "/health/live") == (200, {"status": "live"})


def test_a_second_distributor_cannot_share_the_port(start_distributor: Start, make_settings: Callable[..., Any], distributor_section: dict[str, Any]) -> None:
    from gateway_control.distributor.server import Distributor, ListenUnavailable

    running = start_distributor()
    section = {**distributor_section, "listen": {"address": f"127.0.0.1:{running.port}"}}
    second = Distributor(make_settings(distributor=section))

    async def start() -> None:
        await second.start()

    try:
        with pytest.raises(ListenUnavailable):
            running.call(start())
    finally:
        running.call(second.stop())


@pytest.mark.parametrize("how", ["listen_fails", "cancelled"])
def test_a_start_that_fails_or_is_cancelled_part_way_stops_everything_it_started(
    start_distributor: Start, make_settings: Callable[..., Any], distributor_section: dict[str, Any], monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Whatever `start` did before the failure (the pool, the background tasks, the core) is stopped again."""
    from gateway_control.distributor.server import Distributor, ListenUnavailable

    running = start_distributor()  # only for its event loop and database
    second = Distributor(make_settings(distributor=distributor_section))

    async def listens_never() -> None:
        if how == "listen_fails":
            raise ListenUnavailable("distributor.listen.address")
        await asyncio.Event().wait()

    monkeypatch.setattr(second.core, "start", listens_never)

    async def attempt() -> None:
        task = asyncio.ensure_future(second.start())
        if how == "cancelled":
            deadline = asyncio.get_running_loop().time() + 5
            while not second._tasks:  # the background tasks exist: start is waiting for LISTEN or in the core's start
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("start did not reach its background tasks")
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            task.cancel()
        with pytest.raises(ListenUnavailable if how == "listen_fails" else asyncio.CancelledError):
            await task

    running.call(attempt())

    async def state() -> tuple[bool, bool, bool]:
        return second.stopping, all(task.done() for task in second._tasks), second.db._pool.closed

    assert running.call(state()) == (True, True, True)


# --- addresses -----------------------------------------------------------------------------------


def test_an_ipv6_listen_address_binds_and_serves(
    start_distributor: Start, make_settings: Callable[..., Any], test_ca: TestCa, payments: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """`[::1]:0` for both listeners: the gRPC target keeps its brackets, and the bound ports are the
    ones reported."""
    server = test_ca.issue("distributor-v6", ["::1"])
    server.key_file.chmod(0o600)
    section = {
        "listen": {"address": "[::1]:0"},
        "health_address": "[::1]:0",
        "tls_cert_file": str(server.cert_file),
        "tls_key_file": str(server.key_file),
        "client_ca_file": str(test_ca.ca_file),
    }
    running = start_distributor(settings=make_settings(distributor=section))
    listening = [json.loads(line) for line in capsys.readouterr().err.splitlines() if '"event":"distributor_listening"' in line]
    assert [event["port"] for event in listening] == [running.port] and running.port > 0
    publish_document(running.distributor.settings.dsn, payments, doc(1))
    cert = test_ca.issue_client("edge-1-v6", ["zaaf://node/edge-1"])
    node = FakeNode(running.port, test_ca.ca_file, cert.cert_file, cert.key_file, hello("edge-1"), host="[::1]")
    try:
        assert node.snapshot().revision.generation == 1
    finally:
        node.close()
    health_port = running.distributor.health_port
    assert health_port
    with socket.create_connection(("::1", health_port), timeout=5) as conn:
        conn.sendall(b"GET /health/live HTTP/1.1\r\nhost: x\r\n\r\n")
        assert conn.recv(4096).startswith(b"HTTP/1.1 200 ")


# --- one event per refusal -----------------------------------------------------------------------


def events_for(err: str, node_id: str) -> list[tuple[str, str | None]]:
    found = [json.loads(line) for line in err.splitlines() if line.startswith("{")]
    return [(e["event"], e.get("code")) for e in found if e.get("node_id") == node_id and e["event"].startswith("stream_")]


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (False, (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")),
        (Problem(503, "database_unavailable", "The database is unavailable."), (grpc.StatusCode.UNAVAILABLE, "database_unavailable")),
    ],
)
def test_a_stream_refused_at_accept_is_logged_once(
    start_distributor: Start, connect_node: Connect, payments: str, capsys: pytest.CaptureFixture[str],
    outcome: bool | Problem, expected: tuple[grpc.StatusCode, str],
) -> None:
    """The registration deleted (or the database failing) between the lookup and the accept write:
    one `stream_refused`, never also a `stream_closed` for a stream that was never opened."""
    running = start_distributor()

    async def accepted(_session: Any) -> bool:
        if isinstance(outcome, Problem):
            raise outcome
        return outcome

    running.distributor.status.accepted = accepted  # type: ignore[method-assign]
    capsys.readouterr()
    assert connect_node(running).ended() == expected
    wait_until(lambda: not running.distributor._streams)
    assert events_for(capsys.readouterr().err, "edge-1") == [("stream_refused", expected[1])]


# --- status writes -------------------------------------------------------------------------------


def test_a_failed_seen_flush_keeps_the_marks_for_the_next_one() -> None:
    """Clearing the marks before a failing write lost them: two failed flushes then showed live
    nodes as disconnected (90 s window) until their next message."""
    import asyncio
    import contextlib
    from types import SimpleNamespace

    from gateway_control.distributor.status import StatusWriter

    class DownDatabase:
        @contextlib.asynccontextmanager
        async def connection(self) -> Any:
            raise Problem(503, "database_unavailable", "The database is unavailable.")
            yield

    open_streams = [SimpleNamespace(node_id="edge-1", seen=True), SimpleNamespace(node_id="edge-2", seen=False)]
    with pytest.raises(Problem):
        asyncio.run(StatusWriter(DownDatabase()).flush_seen(open_streams))  # type: ignore[arg-type]
    assert [s.seen for s in open_streams] == [True, False]


def test_the_compatibility_is_written_only_when_it_changes(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    """Every offer wrote `node_status` before the snapshot, even when nothing changed: a publish to
    many streams queued one extra write per stream ahead of the sends (spec §7.3 latency path)."""
    publish_document(database, payments, doc(1))
    running = start_distributor()
    writes: list[list[str]] = []
    real = running.distributor.status.compatibility

    async def counted(session: Any, missing: list[str]) -> None:
        writes.append(missing)
        await real(session, missing)

    running.distributor.status.compatibility = counted  # type: ignore[method-assign]
    node = connect_node(running)
    for generation in (1, 2, 3):
        snapshot = node.snapshot()
        assert snapshot.revision.generation == generation
        node.send(apply_result("edge-1", snapshot))
        if generation < 3:
            publish_document(database, payments, doc(generation + 1))
    assert writes == [[]]
    assert rows(database, "SELECT compatibility FROM node_status WHERE node_id = 'edge-1'") == [("compatible",)]


def test_a_new_stream_resets_the_active_revision_to_what_the_hello_reports(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    """A restarted node (no disk cache in C2) says in Hello that nothing is active: `/nodes` must
    not keep showing the revision it ran before the restart as active and converged."""
    publish_document(database, payments, doc(1))
    running = start_distributor()
    active = "SELECT active_epoch, active_generation, active_sha256 FROM node_status WHERE node_id = 'edge-1'"
    node = connect_node(running)
    snapshot = node.snapshot()
    node.send(apply_result("edge-1", snapshot))
    wait_until(lambda: rows(database, active) == [(1, 1, snapshot.revision.payload_sha256)])
    node.close()
    wait_until(lambda: not running.distributor.sessions.by_node)
    restarted = connect_node(running)
    running.wait_open("edge-1")
    wait_until(lambda: rows(database, active) == [(None, None, None)])
    restarted.close()
    wait_until(lambda: not running.distributor.sessions.by_node)
    connect_node(running, active=snapshot.revision)
    running.wait_open("edge-1")
    wait_until(lambda: rows(database, active) == [(1, 1, snapshot.revision.payload_sha256)])


# --- owner decision D3: a temporary NACK is retried on the same stream ---------------------------


def nack(node_id: str, snapshot: pb.Snapshot, *codes: str) -> pb.NodeMessage:
    return apply_result(node_id, snapshot, ack=False, errors=tuple(pb.ApplyError(code=c, pointer="", message="m") for c in codes))


def resent_after(node: FakeNode, snapshot_id: str, timeout: float = 10.0) -> float:
    """Seconds until the same snapshot arrives again. The timeout is generous: a loaded machine
    only makes a resend later, so only lower bounds on this value are asserted."""
    started = time.monotonic()
    again = node.snapshot(timeout)
    assert again.revision.snapshot_id == snapshot_id
    return time.monotonic() - started


@pytest.fixture
def short_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions, "RETRY_FIRST_SECONDS", 0.25)
    monkeypatch.setattr(sessions, "RETRY_MAX_SECONDS", 1.0)


@pytest.fixture
def scheduled(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, float]]:
    """Every retry the streams schedule, as (snapshot id, delay), with the delay taken from the
    stream loop's own clock. The backoff is checked on these values, not on wall-clock bounds."""
    recorded: list[tuple[str, float]] = []
    real = sessions.Session.schedule_retry

    def record(self: sessions.Session, snapshot: Any, now: float) -> None:
        real(self, snapshot, now)
        recorded.append((snapshot.snapshot_id, self.retry_at - now))

    monkeypatch.setattr(sessions.Session, "schedule_retry", record)
    return recorded


def test_a_temporary_nack_is_resent_with_a_doubling_backoff_until_an_ack(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, short_backoff: None, scheduled: list[tuple[str, float]]
) -> None:
    publish_document(database, payments, doc(1))
    running = start_distributor()
    node = connect_node(running)
    snapshot = node.snapshot()
    waits = []
    for code in ("RELOAD_BUSY", "PREPARE_TIMEOUT", "NOT_READY", "RELOAD_BUSY", "NOT_READY"):
        node.send(nack("edge-1", snapshot, code))
        waits.append(resent_after(node, snapshot.revision.snapshot_id))
    # 0.25, 0.5, 1.0, then capped at 1.0.
    assert [snapshot_id for snapshot_id, _ in scheduled] == [snapshot.revision.snapshot_id] * 5
    assert [delay for _, delay in scheduled] == pytest.approx([0.25, 0.5, 1.0, 1.0, 1.0])
    # Never early: each wait is measured from before the NACK was sent.
    for wait, (_, delay) in zip(waits, scheduled, strict=True):
        assert wait >= delay - 0.02, (waits, scheduled)
    node.send(apply_result("edge-1", snapshot))
    node.no_snapshot(1.5)
    assert node.call.is_active()
    assert len(scheduled) == 5, "an ACK schedules nothing"


@pytest.mark.parametrize(
    "codes",
    [
        ("CONFIG_INVALID",),
        ("RESTART_REQUIRED",),
        ("GENERATION_STALE",),
        ("GENERATION_CONFLICT",),
        ("INTERNAL",),
        ("SHUTTING_DOWN",),
        ("INVALID_VALUE",),
        ("RELOAD_BUSY", "RESTART_REQUIRED"),
        (),
    ],
)
def test_a_permanent_nack_is_never_resent(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, short_backoff: None, codes: tuple[str, ...]
) -> None:
    publish_document(database, payments, doc(1))
    running = start_distributor()
    node = connect_node(running)
    snapshot = node.snapshot()
    node.send(nack("edge-1", snapshot, *codes))
    node.no_snapshot(0.8)
    assert node.call.is_active()


def test_a_newer_revision_replaces_a_pending_retry_and_resets_the_backoff(
    start_distributor: Start,
    connect_node: Connect,
    database: str,
    payments: str,
    monkeypatch: pytest.MonkeyPatch,
    scheduled: list[tuple[str, float]],
) -> None:
    # Generation 1's retry is due only after 30 s, so it cannot race the publish of generation 2;
    # without a reset, the next temporary NACK would wait 60 s.
    monkeypatch.setattr(sessions, "RETRY_FIRST_SECONDS", 30.0)
    publish_document(database, payments, doc(1))
    running = start_distributor()
    node = connect_node(running)
    first = node.snapshot()
    node.send(nack("edge-1", first, "RELOAD_BUSY"))
    wait_until(lambda: len(scheduled) == 1)
    publish_document(database, payments, doc(2))
    second = node.snapshot()
    assert second.revision.generation == 2, "the newer revision, not the pending retry of generation 1"
    monkeypatch.setattr(sessions, "RETRY_FIRST_SECONDS", 0.25)  # read at use time: a reset now waits 0.25 s
    node.send(nack("edge-1", second, "PREPARE_TIMEOUT"))
    assert resent_after(node, second.revision.snapshot_id) >= 0.25 - 0.02
    assert [snapshot_id for snapshot_id, _ in scheduled] == [first.revision.snapshot_id, second.revision.snapshot_id]
    assert [delay for _, delay in scheduled] == pytest.approx([30.0, 0.25]), "the backoff restarted for generation 2"
    node.send(apply_result("edge-1", second))
    node.no_snapshot(1.0)  # generation 1 never comes back
    assert len(scheduled) == 2


def test_a_new_stream_starts_the_backoff_again(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, short_backoff: None, scheduled: list[tuple[str, float]]
) -> None:
    publish_document(database, payments, doc(1))
    running = start_distributor()
    older = connect_node(running)
    snapshot = older.snapshot()
    for _ in range(2):
        older.send(nack("edge-1", snapshot, "RELOAD_BUSY"))
        resent_after(older, snapshot.revision.snapshot_id)
    newer = connect_node(running)
    snapshot = newer.snapshot()
    newer.send(nack("edge-1", snapshot, "RELOAD_BUSY"))
    resent_after(newer, snapshot.revision.snapshot_id)
    assert [delay for _, delay in scheduled] == pytest.approx([0.25, 0.5, 0.25]), "1 x the first delay, not 4 x"


RESTORED: dict[str, Any] = {**DOCUMENT, "metadata": {"name": "restored-2"}}


@pytest.mark.parametrize("restore", ["replaced", "republished", "dropped"])
def test_a_restore_cancels_a_pending_retry_of_a_lost_revision(
    start_distributor: Start,
    connect_node: Connect,
    database: str,
    payments: str,
    monkeypatch: pytest.MonkeyPatch,
    scheduled: list[tuple[str, float]],
    restore: str,
) -> None:
    """Generation 3 is NACKed for a temporary reason, then a restore loses it. The pass
    that sees the restore cancels the retry: the database, not the stream, decides what is sent.
    `replaced`: the reconcile finds generation 2; `republished`: the claim installs a new
    generation 2; `dropped`: no revision is left."""
    monkeypatch.setattr(sessions, "RETRY_FIRST_SECONDS", 3.0)  # far more than one pass takes
    for n in (1, 2, 3):
        publish_document(database, payments, doc(n))
    running = start_distributor()
    node = connect_node(running)
    third = node.snapshot()
    assert third.revision.generation == 3
    node.send(nack("edge-1", third, "RELOAD_BUSY"))
    wait_until(lambda: len(scheduled) == 1)
    consumer = running.distributor.consumer
    if restore == "replaced":
        restore_losing(database, payments, 3)
        expected: tuple[int, int, bytes] | None = (1, 2, hashlib.sha256(canonical_bytes(doc(2))).digest())
    elif restore == "republished":
        restore_losing(database, payments, 2)
        publish_document(database, payments, RESTORED)
        expected = (1, 2, hashlib.sha256(canonical_bytes(RESTORED)).digest())
    else:
        restore_losing(database, payments, 1)
        expected = None
    running.loop.call_soon_threadsafe(consumer.wake)  # a restore sends no NOTIFY; skip the 5 s poll

    def reconciled() -> bool:
        cached = consumer.cache.get(UUID(payments))
        return (cached.target.key if cached is not None else None) == expected

    wait_until(reconciled)
    node.no_snapshot(3.5)  # past the retry's due time: the lost generation 3 is never sent again
    assert node.call.is_active()
    assert len(scheduled) == 1


# --- stream liveness (owner decision OD2) ---------------------------------------------------------


class NodeProcess:
    """A FakeNode in a process of its own (`fake_node.main`), which ACKs every snapshot. `pause`
    stops the process (SIGSTOP): nothing reads its socket any more, so the distributor's writes stall
    once the flow-control windows are full, as with a node that stopped reading."""

    def __init__(self, running: RunningDistributor, test_ca: TestCa, node_id: str) -> None:
        cert = test_ca.issue_client(f"{node_id}-{uuid.uuid4().hex[:8]}", [f"zaaf://node/{node_id}"])
        script = Path(__file__).with_name("fake_node.py")
        args = [str(running.port), str(test_ca.ca_file), str(cert.cert_file), str(cert.key_file), node_id]
        self.process = subprocess.Popen([sys.executable, str(script), *args], stdout=subprocess.PIPE, text=True)
        assert self.process.stdout is not None
        assert self.process.stdout.readline().strip() == "started"

    def pause(self) -> None:
        os.kill(self.process.pid, signal.SIGSTOP)

    def close(self) -> None:
        if self.process.poll() is None:
            os.kill(self.process.pid, signal.SIGCONT)
            self.process.kill()
        self.process.wait(10)
        assert self.process.stdout is not None
        self.process.stdout.close()


@pytest.fixture
def node_process(test_ca: TestCa) -> Iterator[Callable[..., NodeProcess]]:
    started: list[NodeProcess] = []

    def start(running: RunningDistributor, node_id: str = "edge-1") -> NodeProcess:
        started.append(NodeProcess(running, test_ca, node_id))
        return started[-1]

    yield start
    for node in started:
        node.close()


def big(n: int) -> dict[str, Any]:
    """A document of about 3 MB: far more than gRPC's flow-control windows and socket buffers hold."""
    return {**doc(n), "padding": "x" * 3_000_000}


def wait_stalled(running: RunningDistributor, generation: int) -> None:
    """Until the stream of edge-1 is writing `generation` and the write does not complete."""
    wait_until(lambda: (running.distributor.sessions.by_node["edge-1"].newest or (0, 0))[1] == generation)
    time.sleep(0.5)
    assert running.distributor.sessions.by_node["edge-1"].in_flight is None, "the write completed"


def test_a_node_that_stops_reading_is_closed_after_the_write_deadline(
    start_distributor: Start, node_process: Callable[..., NodeProcess], database: str, payments: str,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sessions, "WRITE_TIMEOUT_SECONDS", 1.0)
    running = start_distributor()
    node = node_process(running)
    running.wait_open("edge-1")
    node.pause()
    publish_document(database, payments, big(1))
    wait_stalled(running, 1)
    # Ended at the deadline; before OD2 the handler waited in the write for as long as the connection lived.
    wait_until(lambda: not running.distributor._streams and not running.distributor.sessions.by_node, timeout=5)
    assert ("stream_closed", "write_timeout") in events_for(capsys.readouterr().err, "edge-1")
    wait_until(lambda: rows(database, "SELECT connected FROM node_status") == [(False,)])


def test_superseding_a_stalled_stream_ends_its_handler(
    start_distributor: Start, node_process: Callable[..., NodeProcess], database: str, payments: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A node that stops reading and reconnects, again and again: each superseded handler ends at once
    (cancelled, not only sent a close event), so only one live handler is left. Before OD2 each one
    stayed stuck in its write and outside the 1000-stream count."""
    monkeypatch.setattr(sessions, "WRITE_TIMEOUT_SECONDS", 60.0)  # the deadline must not be what ends them
    running = start_distributor()
    by_node = running.distributor.sessions.by_node
    older = None
    for n in range(3):
        # A small newest revision, so the fresh connection's flow-control windows stay small.
        small = publish_document(database, payments, doc(n))
        node = node_process(running)
        # A new stream for edge-1 that ACKed the small revision, and no other live handler.
        wait_until(lambda: by_node.get("edge-1") not in (None, older), timeout=10)
        current = by_node["edge-1"]
        wait_until(lambda: (current.newest or (0, 0))[1] == small and current.in_flight is None, timeout=10)
        wait_until(lambda: len(running.distributor._streams) == 1, timeout=5)
        node.pause()
        wait_stalled(running, publish_document(database, payments, big(n)))
        older = current
    node_process(running)  # supersedes the last stalled one
    wait_until(lambda: by_node.get("edge-1") is not older, timeout=10)
    wait_until(lambda: len(running.distributor._streams) == 1, timeout=5)


def test_the_stream_cap_counts_live_handlers_not_only_the_registry(
    start_distributor: Start, node_process: Callable[..., NodeProcess], connect_node: Connect, database: str,
    payments: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A superseded handler that has not ended yet still holds its stream and its snapshot, so it
    counts against `MAX_STREAMS` (OD2). Here it waits for its closing status, which a stalled peer
    never takes; before OD2 only the registry (one stream per node id) was counted."""
    monkeypatch.setattr(sessions, "MAX_STREAMS", 2)
    monkeypatch.setattr(sessions, "WRITE_TIMEOUT_SECONDS", 60.0)
    monkeypatch.setattr(sessions, "CLOSE_TIMEOUT_SECONDS", 30.0)
    register_node(database, "edge-2", payments)
    running = start_distributor()
    by_node = running.distributor.sessions.by_node
    small = publish_document(database, payments, doc(1))
    stalled = node_process(running)
    wait_until(lambda: "edge-1" in by_node and by_node["edge-1"].newest == (1, small) and by_node["edge-1"].in_flight is None)
    stalled.pause()
    wait_stalled(running, publish_document(database, payments, big(2)))
    older = by_node["edge-1"]
    connect_node(running, "edge-1").snapshot()  # supersedes the stalled stream
    assert by_node["edge-1"] is not older and len(running.distributor._streams) == 2
    assert connect_node(running, "edge-2").ended() == (grpc.StatusCode.RESOURCE_EXHAUSTED, "too_many_streams")


# --- gRPC server limits (owner decisions OD2 and OD3) ---------------------------------


def test_the_server_gets_keepalive_handshake_connection_and_rpc_limits(
    start_distributor: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway_distributor import server

    seen: list[dict[str, Any]] = []
    real = grpc.aio.server

    def recording(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(server.grpc.aio, "server", recording)
    start_distributor()
    [kwargs] = seen
    assert kwargs["maximum_concurrent_rpcs"] == 1100
    assert dict(kwargs["options"]) == {
        "grpc.max_receive_message_length": 256 * 1024,
        "grpc.max_send_message_length": 8 * 1024 * 1024,
        "grpc.so_reuseport": 0,
        "grpc.keepalive_time_ms": 20_000,
        "grpc.keepalive_timeout_ms": 10_000,
        "grpc.http2.ping_timeout_ms": 10_000,
        "grpc.http2.max_pings_without_data": 0,
        "grpc.server_handshake_timeout_ms": 5_000,
        "grpc.max_connection_idle_ms": 30_000,
        "grpc.max_connection_age_ms": 3_600_000,
        "grpc.max_connection_age_grace_ms": 300_000,
    }


def test_a_connection_that_never_starts_tls_is_closed_at_the_handshake_timeout(
    start_distributor: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway_distributor import server

    monkeypatch.setattr(server, "HANDSHAKE_TIMEOUT_MS", 300)
    running = start_distributor()
    with socket.create_connection(("127.0.0.1", running.port), timeout=5) as idle:
        started = time.monotonic()
        try:
            received = idle.recv(1)
        except ConnectionResetError:
            received = b""
        assert received == b""  # closed by the server; gRPC's default would wait 120 s
        assert time.monotonic() - started < 3


def test_keepalive_cuts_a_paused_node_and_spares_a_live_one(
    start_distributor: Start, node_process: Callable[..., NodeProcess], connect_node: Connect, database: str,
    payments: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keepalive cuts a peer that stopped answering at the transport, also where the stream's own
    timers do not (here: idle and heartbeat pushed out of the way). A live node answers the PINGs,
    and neither side calls them too many."""
    from gateway_distributor import server

    monkeypatch.setattr(server, "KEEPALIVE_TIME_MS", 200)
    monkeypatch.setattr(server, "KEEPALIVE_TIMEOUT_MS", 500)
    monkeypatch.setattr(sessions, "IDLE_TIMEOUT_SECONDS", 120.0)
    monkeypatch.setattr(sessions, "HEARTBEAT_SECONDS", 120.0)
    register_node(database, "edge-2", payments)
    running = start_distributor()
    by_node = running.distributor.sessions.by_node
    live = connect_node(running, "edge-2")
    paused = node_process(running, "edge-1")
    wait_until(lambda: {"edge-1", "edge-2"} <= set(by_node))
    paused.pause()
    wait_until(lambda: "edge-1" not in by_node, timeout=5)
    time.sleep(1.0)  # about five more PINGs for the live node
    assert live.call.is_active() and "edge-2" in by_node
    publish_document(database, payments, doc(1))
    assert live.snapshot().revision.generation == 1


def test_the_rpc_cap_and_the_connection_age_apply(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway_distributor import server

    monkeypatch.setattr(sessions, "MAX_STREAMS", 1)
    monkeypatch.setattr(server, "RPC_HEADROOM", 0)
    monkeypatch.setattr(server, "MAX_CONNECTION_AGE_MS", 1_000)
    monkeypatch.setattr(server, "MAX_CONNECTION_AGE_GRACE_MS", 500)
    register_node(database, "edge-2", payments)
    running = start_distributor()
    first = connect_node(running, "edge-1")
    running.wait_open("edge-1")
    # gRPC refuses the second RPC itself, before the handler and its own `too_many_streams`.
    assert connect_node(running, "edge-2").ended() == (grpc.StatusCode.RESOURCE_EXHAUSTED, "Concurrent RPC limit exceeded!")
    # The first stream's connection reaches its age (+-10 %) and grace: it ends, and the node reconnects.
    started = time.monotonic()
    first.ended(timeout=5)
    assert time.monotonic() - started < 4
    connect_node(running, "edge-1")
    running.wait_open("edge-1")


# --- C3: per-node desired revision (spec §4.5, §9) and the accept fixes -------------------------


def transition(database: str, set_id: str, generation: int, state: str) -> None:
    """A rollout state change as the Admin API or the monitor commits it (version + 1, NOTIFY)."""
    promoted = state == "promoted"
    execute(
        database,
        """UPDATE rollouts SET state = %s, version = version + 1, promoted_by = CASE WHEN %s THEN 't' END,
                              promoted_at = CASE WHEN %s THEN now() END, ended_at = CASE WHEN %s THEN now() END
           WHERE set_id = %s AND target_generation = %s""",
        (state, promoted, promoted, promoted, set_id, generation),
    )
    execute(database, "SELECT pg_notify('gateway_control_outbox', %s)", (set_id,))


@pytest.fixture
def retracts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[UUID, str | None]]:
    """One entry per `SessionRegistry.retract` call, appended after it ran: (set id, state of the
    plan the consumer now holds; None: dropped). The consumer reports a changed plan only after it
    reconciled and fanned it out, so waiting for an entry proves it reacted (no sleeps)."""
    seen: list[tuple[UUID, str | None]] = []
    real = sessions.SessionRegistry.retract

    def record(self: sessions.SessionRegistry, set_id: UUID, current: Any) -> None:
        real(self, set_id, current)
        seen.append((set_id, current.state if current is not None else None))

    monkeypatch.setattr(sessions.SessionRegistry, "retract", record)
    return seen


def reacted_to(retracts: list[tuple[UUID, str | None]], change: Callable[[], None]) -> None:
    """Makes `change` and waits until the consumer has reconciled and reported it."""
    before = len(retracts)
    change()
    wait_until(lambda: len(retracts) > before)


def test_a_canary_sends_the_target_to_the_cohort_and_the_baseline_to_the_others(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, retracts: list[tuple[UUID, str | None]]
) -> None:
    register_node(database, "edge-2", payments)
    publish_document(database, payments, doc(1))
    publish_document(database, payments, doc(2), cohort=("edge-1",))
    running = start_distributor()
    canary, other = connect_node(running), connect_node(running, "edge-2")

    def applied(node: FakeNode, node_id: str) -> tuple[int, int]:
        """The next snapshot, ACKed (one is in flight at a time); returns (epoch, generation)."""
        snapshot = node.snapshot()
        node.send(apply_result(node_id, snapshot))
        return (int(snapshot.revision.epoch), snapshot.revision.generation)

    assert (applied(canary, "edge-1"), applied(other, "edge-2")) == ((1, 2), (1, 1))

    def rows_sent() -> list[tuple[str, int | None]]:
        return rows(database, "SELECT node_id, last_sent_generation FROM node_status ORDER BY node_id")

    # `last_sent_*` is written after the snapshot is on the wire, so a node can ACK before the row lands.
    wait_until(lambda: rows_sent() == [("edge-1", 2), ("edge-2", 1)])
    assert rows_sent() == [("edge-1", 2), ("edge-2", 1)], "last_sent_* records each node's own desired revision"

    reacted_to(retracts, lambda: transition(database, payments, 2, "halted"))
    assert retracts[-1][1] == "halted", "the consumer holds the halted plan and has offered it to every stream"
    other.no_snapshot(0.5)  # a halt holds: the others stay on the baseline
    canary.no_snapshot(0.5)
    reacted_to(retracts, lambda: transition(database, payments, 2, "promoted"))
    assert retracts[-1][1] == "promoted"
    assert applied(other, "edge-2") == (1, 2)
    canary.no_snapshot(0.5)  # it already runs the target

    publish_document(database, payments, doc(3), cohort=("edge-1",))
    assert applied(canary, "edge-1") == (1, 3)  # the same pass offered the plan to both streams
    other.no_snapshot(0.5)

    def fence() -> None:
        execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (payments,))
        execute(database, "SELECT pg_notify('gateway_control_outbox', %s)", (payments,))

    reacted_to(retracts, fence)
    assert (applied(canary, "edge-1"), applied(other, "edge-2")) == ((2, 3), (2, 2)), "a fence resends each node its own revision"


def test_a_first_publish_with_canaries_sends_nothing_to_the_others(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    register_node(database, "edge-2", payments)
    publish_document(database, payments, doc(1), cohort=("edge-1",))
    running = start_distributor()
    canary, other = connect_node(running), connect_node(running, "edge-2")
    assert canary.snapshot().revision.generation == 1
    other.no_snapshot(1.0)
    assert rows(database, "SELECT compatibility FROM node_status WHERE node_id = 'edge-2'") == [("unknown",)]
    transition(database, payments, 1, "promoted")
    assert other.snapshot().revision.generation == 1


def test_a_rollback_reaches_every_node_at_once_even_with_a_halted_canary(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    register_node(database, "edge-2", payments)
    publish_document(database, payments, doc(1))
    publish_document(database, payments, doc(2), cohort=("edge-1",))
    transition(database, payments, 2, "halted")
    running = start_distributor()
    canary, other = connect_node(running), connect_node(running, "edge-2")
    first = (canary.snapshot(), other.snapshot())
    assert [s.revision.generation for s in first] == [2, 1]
    canary.send(nack("edge-1", first[0], "ROUTE_INVALID"))
    other.send(apply_result("edge-2", first[1]))
    publish_document(database, payments, doc(1))  # what a rollback to 1 commits: generation 3, immediate
    assert (canary.snapshot().revision.generation, other.snapshot().revision.generation) == (3, 3)
    assert rows(database, "SELECT target_generation, state FROM rollouts ORDER BY 1") == [(1, "promoted"), (2, "superseded"), (3, "promoted")]


def test_accept_writes_only_for_a_node_still_registered_to_the_set_and_resets_compatibility(
    start_distributor: Start, database: str, payments: str
) -> None:
    from gateway_control.store import node_status as status_store

    running = start_distributor()
    other = UUID(insert_set(database, "orders"))
    execute(database, "INSERT INTO node_status (node_id, compatibility, missing_capabilities) VALUES ('edge-1', 'incompatible', '{lua_plugins}')")
    now = dt.datetime.now(dt.UTC)
    fields: dict[str, Any] = {
        "runtime_version": "0.2.0", "capabilities": ["routing"], "payload_formats": [], "cert_serial": "ab",
        "cert_not_after": now, "reported": (None, None, None),
    }

    async def accept(set_id: UUID) -> dt.datetime | None:
        async with running.distributor.db.connection() as conn, conn.transaction():
            result: dt.datetime | None = await status_store.accepted(conn, "edge-1", set_id, **fields)
            return result

    assert running.call(accept(other)) is None, "registered to another set: nothing is written"
    assert rows(database, "SELECT connected, compatibility FROM node_status WHERE node_id = 'edge-1'") == [(False, "incompatible")]
    assert running.call(accept(UUID(payments))) is not None
    assert rows(database, "SELECT connected, compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
        (True, "unknown", [])
    ]
    execute(database, "DELETE FROM node_identities WHERE node_id = 'edge-1'")
    assert running.call(accept(UUID(payments))) is None
    assert rows(database, "SELECT count(*) FROM node_status") == [(0,)]


def test_a_node_moved_to_another_set_between_lookup_and_accept_is_refused(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registration is read before Hello; a move committed before the accept write
    refuses the stream instead of writing a status row for the old set."""
    from gateway_control.distributor import server

    running = start_distributor()
    other = insert_set(database, "orders")
    real = server.Distributor.registered_set

    async def then_moved(self: Any, node_id: str) -> UUID | None:
        found = await real(self, node_id)
        await asyncio.to_thread(execute, database, "DELETE FROM node_identities WHERE node_id = %s", (node_id,))
        await asyncio.to_thread(register_node, database, node_id, other)
        return found

    monkeypatch.setattr(server.Distributor, "registered_set", then_moved)
    node = connect_node(running)
    assert node.ended() == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
    assert rows(database, "SELECT count(*) FROM node_status") == [(0,)]


# --- the per-node retract rule, nodes outside the plan's cohort ---------------------------------


def plan_with(state: str, version: int, cohort: tuple[str, ...] = ("edge-1",), epoch: int = 1) -> plan_cache.SetPlan:
    """A set's plan over generations 1 (baseline) and 2 (target), without a database."""
    set_id = UUID(int=7)

    def snapshot(generation: int) -> plan_cache.SetSnapshot:
        data = canonical_bytes(doc(generation))
        return plan_cache.SetSnapshot(set_id, epoch, generation, hashlib.sha256(data).digest(), data, ("routing", "managed"))

    return plan_cache.SetPlan(set_id, epoch, UUID(int=9), version, state, frozenset(cohort), snapshot(2), snapshot(1))


def session_with_retry(node_id: str, retry: plan_cache.SetSnapshot | None) -> sessions.Session:
    session = sessions.Session(node_id, UUID(int=7), None, None, "test")  # type: ignore[arg-type]
    if retry is not None:
        session.schedule_retry(retry, 0.0)
    return session


def test_registry_retract_compares_a_retry_with_the_nodes_own_desired_snapshot() -> None:
    canary_open = plan_with("canary", 1)
    halted = plan_with("halted", 2)
    promoted = plan_with("promoted", 3)
    registry = sessions.SessionRegistry()
    cohort_node = session_with_retry("edge-1", canary_open.target)  # the cohort's retry is of the target
    other_node = session_with_retry("edge-2", canary_open.baseline)  # everyone else's is of the baseline
    registry.add(cohort_node)
    registry.add(other_node)

    registry.retract(canary_open.set_id, halted)
    assert (cohort_node.retry, other_node.retry) == (canary_open.target, canary_open.baseline), (
        "a state change that leaves each node's desired snapshot as it was keeps its retry"
    )
    registry.retract(canary_open.set_id, halted)  # the same plan again (a later pass): still nothing to cancel
    assert (cohort_node.retry is not None, other_node.retry is not None) == (True, True)
    registry.retract(canary_open.set_id, promoted)
    assert cohort_node.retry is not None, "the cohort already had the target"
    assert other_node.retry is None and other_node.retry_delay is None, "the others' desired snapshot is now the target: the baseline retry is cancelled"
    registry.retract(canary_open.set_id, None)
    assert cohort_node.retry is None, "the set's plan was dropped (a restore): nothing is retried"


def test_registry_retract_ignores_other_sets_and_nodes_without_a_retry() -> None:
    registry = sessions.SessionRegistry()
    mine = session_with_retry("edge-1", plan_with("canary", 1).target)
    foreign = sessions.Session("edge-9", UUID(int=8), None, None, "test")  # type: ignore[arg-type]
    foreign.schedule_retry(plan_with("canary", 1).target, 0.0)
    idle = session_with_retry("edge-3", None)
    for session in (mine, foreign, idle):
        registry.add(session)
    registry.retract(UUID(int=7), None)
    assert (mine.retry, foreign.retry is not None, idle.retry) == (None, True, None)


def test_a_non_cohort_nodes_pending_retry_of_the_baseline_survives_a_halt(
    start_distributor: Start,
    connect_node: Connect,
    database: str,
    payments: str,
    monkeypatch: pytest.MonkeyPatch,
    scheduled: list[tuple[str, float]],
    retracts: list[tuple[UUID, str | None]],
) -> None:
    """The halt changes the plan key but not what edge-2 should run: its D3 retry stays and is sent."""
    monkeypatch.setattr(sessions, "RETRY_FIRST_SECONDS", 3.0)  # far more than the consumer needs to react
    register_node(database, "edge-2", payments)
    publish_document(database, payments, doc(1))
    publish_document(database, payments, doc(2), cohort=("edge-1",))
    running = start_distributor()
    canary, other = connect_node(running), connect_node(running, "edge-2")
    canary.send(apply_result("edge-1", canary.snapshot()))
    baseline = other.snapshot()
    assert baseline.revision.generation == 1
    other.send(nack("edge-2", baseline, "RELOAD_BUSY"))
    wait_until(lambda: len(scheduled) == 1)

    reacted_to(retracts, lambda: transition(database, payments, 2, "halted"))
    assert retracts[-1][1] == "halted"
    assert resent_after(other, baseline.revision.snapshot_id) >= 1.0, "the retry of generation 1 is still sent, after its backoff"
    assert len(scheduled) == 1


def test_a_pending_retry_is_cancelled_when_the_nodes_desired_revision_changes(
    start_distributor: Start,
    connect_node: Connect,
    database: str,
    payments: str,
    monkeypatch: pytest.MonkeyPatch,
    scheduled: list[tuple[str, float]],
    retracts: list[tuple[UUID, str | None]],
) -> None:
    monkeypatch.setattr(sessions, "RETRY_FIRST_SECONDS", 1.5)
    register_node(database, "edge-2", payments)
    publish_document(database, payments, doc(1))
    publish_document(database, payments, doc(2), cohort=("edge-1",))
    running = start_distributor()
    canary, other = connect_node(running), connect_node(running, "edge-2")
    canary.send(apply_result("edge-1", canary.snapshot()))
    baseline = other.snapshot()
    other.send(nack("edge-2", baseline, "RELOAD_BUSY"))
    wait_until(lambda: len(scheduled) == 1)

    reacted_to(retracts, lambda: transition(database, payments, 2, "promoted"))
    target = other.snapshot()
    assert target.revision.generation == 2, "promotion: edge-2's desired revision is now the target"
    other.send(apply_result("edge-2", target))
    other.no_snapshot(2.5)  # past the retry's due time: the baseline is never sent again
    assert len(scheduled) == 1


def test_a_node_registered_after_the_plan_was_built_gets_the_baseline(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    publish_document(database, payments, doc(1))
    publish_document(database, payments, doc(2), cohort=("edge-1",))
    running = start_distributor()
    wait_until(lambda: UUID(payments) in running.distributor.consumer.cache)
    register_node(database, "edge-3", payments)
    late = connect_node(running, "edge-3")
    assert late.snapshot().revision.generation == 1, "the cohort is frozen at publish: a later node is not in it"
    wait_until(lambda: rows(database, "SELECT last_sent_generation FROM node_status WHERE node_id = 'edge-3'") == [(1,)])


def test_a_deregistered_node_has_its_stream_closed_and_is_offered_nothing_more(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, retracts: list[tuple[UUID, str | None]]
) -> None:
    register_node(database, "edge-2", payments)
    publish_document(database, payments, doc(1))
    publish_document(database, payments, doc(2), cohort=("edge-1",))
    running = start_distributor()
    canary, other = connect_node(running), connect_node(running, "edge-2")
    canary.send(apply_result("edge-1", canary.snapshot()))
    other.send(apply_result("edge-2", other.snapshot()))
    execute(database, "DELETE FROM node_identities WHERE node_id = 'edge-2'")
    assert other.ended() == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
    wait_until(lambda: "edge-2" not in running.distributor.sessions.by_node)
    reacted_to(retracts, lambda: publish_document(database, payments, doc(3)))  # immediate: promoted for everyone
    assert canary.snapshot().revision.generation == 3
    other.no_snapshot(0.3)
    assert rows(database, "SELECT count(*) FROM node_status WHERE node_id = 'edge-2'") == [(0,)]
