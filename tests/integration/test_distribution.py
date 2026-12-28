"""C2 end to end (spec §11): a real `gatewayd --managed`, the real Admin API and the real
distributor against PostgreSQL 17 from `initdb`, with the test CA. Enroll, publish, ACK, NACK,
restart, reconnect, capabilities, rotation and the no-secrets proof."""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from conftest import REPO, backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, private_dir, wait_for
from fake_node import FakeNode, apply_result, hello, pb
from pgcluster import PgServer, postgres_17
from pki import TestCa
from upstreams import free_port

from gateway_control.distributor.capabilities import NAMES

__all__ = ["keep_logs_on_failure"]  # autouse: logs of a failed test are kept (control_plane.py)


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture
def cp(pg: PgServer, tmp_path: Path, ca: TestCa) -> Iterator[ControlPlane]:
    control_plane = ControlPlane(pg, tmp_path, ca)
    yield control_plane
    control_plane.stop()


@pytest.fixture
def start_node(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., ManagedNode]]:
    started: list[ManagedNode] = []

    def start(node_id: str = "edge-1") -> ManagedNode:
        node = ManagedNode(ca, node_id, cp.port)
        started.append(node)
        return node

    yield start
    for node in started:
        node.stop()


@pytest.fixture
def fake_nodes(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., FakeNode]]:
    opened: list[FakeNode] = []

    def connect(node_id: str, **hello_fields: Any) -> FakeNode:
        cert = ca.issue_client(f"{node_id}-{time.monotonic_ns()}", [f"zaaf://node/{node_id}"])
        node = FakeNode(cp.port, ca.ca_file, cert.cert_file, cert.key_file, hello(node_id, **hello_fields))
        opened.append(node)
        return node

    yield connect
    for node in opened:
        node.close()


def upstream(port: int) -> str:
    response = httpx.get(f"http://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5)
    assert response.status_code == 200, response.text
    return response.headers["x-upstream"]


def enrolled(cp: ControlPlane, *node_ids: str) -> str:
    set_id = cp.create_set("payments")
    for node_id in node_ids:
        cp.register(node_id, set_id)
    return set_id


def sent(cp: ControlPlane, snapshot_id: str) -> list[dict[str, Any]]:
    return [e for e in cp.distributor_events("snapshot_sent") if e["snapshot_id"] == snapshot_id]


def at(event: dict[str, Any]) -> float:
    """The distributor's `ts` (UTC, milliseconds) in seconds."""
    return datetime.fromisoformat(event["ts"].replace("Z", "+00:00")).timestamp()


def converged(cp: ControlPlane, set_id: str, node_id: str, generation: int) -> bool:
    item = cp.node(set_id, node_id)
    return bool(item["converged"]) and item["active"]["generation"] == generation


def test_before_any_publish_the_node_waits_without_listeners(cp: ControlPlane, start_node: Callable[..., ManagedNode]) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    wait_for(lambda: cp.node(set_id, "edge-1")["connected"], 15, "the node to connect")
    assert node.request("GET", "/health/ready") == (503, {"ready": False, "reasons": ["no_snapshot"]})
    status = node.status()
    assert (status["generation"], status["listeners"], status["managed"]["state"]) == (0, [], "waiting_for_snapshot")
    assert status["managed"]["control_plane"]["connected"] is True
    assert cp.nodes(set_id)["desired"]["generation"] == 0


def test_publish_reaches_three_nodes_within_two_seconds_and_traffic_switches(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1", "edge-2", "edge-3")
    node = start_node()
    others = {node_id: fake_nodes(node_id) for node_id in ("edge-2", "edge-3")}
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 3, 15, "three connected nodes")
    port = free_port()
    a, b = echo("echo-a"), echo("echo-b")
    for name, address, generation in (("echo-a", a.address, 1), ("echo-b", b.address, 2)):
        _, committed = cp.publish(set_id, document(port, node.socket, [backend(name, address)]))
        for node_id, other in others.items():
            snapshot = other.snapshot(timeout=5)
            assert snapshot.revision.generation == generation
            assert time.monotonic() - committed <= 2.0
            other.send(apply_result(node_id, snapshot))
        wait_for(lambda g=generation: converged(cp, set_id, "edge-1", g), 5, "the real node's ACK")
        assert time.monotonic() - committed <= 2.0 + 0.5  # 0.5 s for the polling of /nodes
        assert upstream(port) == name
        wait_for(lambda: cp.nodes(set_id)["summary"]["converged"] == 3, 5, "three ACKs")


def test_nacks_keep_the_old_config_and_show_their_pointer(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    port = free_port()
    a = echo("echo-a")
    broken_tls = backend("echo-a", a.address, tls={"enabled": True, "ca_file": "/nonexistent/upstream-ca.pem", "server_name": "echo.local"})
    # A bad first snapshot is NACKed and the node keeps waiting.
    cp.publish(set_id, document(port, node.socket, [broken_tls]))
    wait_for(lambda: (cp.node(set_id, "edge-1")["last_result"] or {}).get("status") == "nack", 15, "the NACK")
    error = cp.node(set_id, "edge-1")["last_result"]["errors"][0]
    assert error["pointer"] == "/spec/backends/0/tls/ca_file"
    assert node.proc.poll() is None
    assert node.request("GET", "/health/ready")[1]["reasons"] == ["no_snapshot"]
    # A valid one makes it ready.
    cp.publish(set_id, document(port, node.socket, [backend("echo-a", a.address)]))
    wait_for(lambda: converged(cp, set_id, "edge-1", 2), 15, "the first ACK")
    wait_for(lambda: node.request("GET", "/health/ready")[0] == 200, 10, "readiness")
    # A later failure keeps the active config serving.
    cp.publish(set_id, document(port, node.socket, [broken_tls]))
    wait_for(lambda: cp.node(set_id, "edge-1")["last_result"]["generation"] == 3, 15, "the second NACK")
    item = cp.node(set_id, "edge-1")
    assert (item["last_result"]["status"], item["active"]["generation"], item["converged"]) == ("nack", 2, False)
    assert upstream(port) == "echo-a"


def test_a_managed_snapshot_naming_a_plugin_socket_outside_the_allowed_roots_is_refused(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    """C4d: a managed node accepts plugin servers, but only a socket inside `files.allowed_roots`
    (the default root is the bootstrap file's directory, which does not hold `/run/gateway-plugin`).
    The node lists `python_plugins`, so the control plane distributes the document, and the node
    answers with a permanent NACK at the socket's pointer without calling the socket."""
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    port = free_port()
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["spec"]["plugin_servers"] = [{"id": "enrich", "socket_path": "/run/gateway-plugin/enrich.sock"}]
    cp.publish(set_id, config)
    wait_for(lambda: (cp.node(set_id, "edge-1")["last_result"] or {}).get("status") == "nack", 15, "the NACK")
    error = cp.node(set_id, "edge-1")["last_result"]["errors"][0]
    assert (error["code"], error["pointer"]) == ("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")
    assert "/run/gateway-plugin" not in json.dumps(cp.node(set_id, "edge-1")["last_result"])
    assert node.proc.poll() is None
    # The node keeps waiting for a usable snapshot.
    assert node.request("GET", "/health/ready")[1]["reasons"] == ["no_snapshot"]


def test_a_listener_change_is_restart_required_until_the_node_restarts(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    a = echo("echo-a")
    first_port, second_port = free_port(), free_port()
    cp.publish(set_id, document(first_port, node.socket, [backend("echo-a", a.address)]))
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the first ACK")
    cp.publish(set_id, document(second_port, node.socket, [backend("echo-a", a.address)]))
    wait_for(lambda: cp.node(set_id, "edge-1")["last_result"]["generation"] == 2, 15, "the NACK")
    errors = cp.node(set_id, "edge-1")["last_result"]["errors"]
    assert [(e["code"], e["pointer"]) for e in errors] == [("RESTART_REQUIRED", "/spec/listeners/0/address")]
    assert upstream(first_port) == "echo-a"
    # A permanent NACK is never resent (D3): a retry would come after 1 s.
    time.sleep(2.5)
    assert len(sent(cp, f"{set_id}/1/2")) == 1
    node.restart()
    wait_for(lambda: converged(cp, set_id, "edge-1", 2), 30, "convergence after the restart")
    wait_for(lambda: node.request("GET", "/health/ready")[0] == 200, 10, "readiness")
    assert upstream(second_port) == "echo-a"


def test_a_lost_distributor_keeps_the_node_serving_and_it_catches_up_with_the_newest(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    port = free_port()
    servers = {name: echo(name) for name in ("echo-a", "echo-b", "echo-c")}
    cp.publish(set_id, document(port, node.socket, [backend("echo-a", servers["echo-a"].address)]))
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the first ACK")
    cp.kill_distributor()
    wait_for(lambda: not node.status()["managed"]["control_plane"]["connected"], 40, "the node to notice")
    assert node.request("GET", "/health/ready")[0] == 200
    assert upstream(port) == "echo-a"
    for name in ("echo-b", "echo-c"):
        cp.publish(set_id, document(port, node.socket, [backend(name, servers[name].address)]))
    cp.start_distributor()
    wait_for(lambda: converged(cp, set_id, "edge-1", 3), 90, "convergence after the restart")  # backoff ≤ 60 s
    assert upstream(port) == "echo-c"
    applied = [e["snapshot_id"].rsplit("/", 1)[1] for e in node.applied()]
    assert "2" not in applied and applied.count("3") == 1


def test_a_node_registered_late_connects_at_once_after_sighup(cp: ControlPlane, start_node: Callable[..., ManagedNode]) -> None:
    set_id = cp.create_set("payments")
    node = start_node()
    wait_for(
        lambda: "node_not_registered" in (node.status()["managed"]["control_plane"]["last_error"] or "")
        and node.status()["managed"]["control_plane"]["next_attempt_at_ms"] - time.time() * 1000 > 3000,
        60,
        "a backoff of more than 3 s",
    )
    assert any(e["level"] == "error" for e in node.events("managed_disconnected"))
    cp.register("edge-1", set_id)
    sent = time.monotonic()
    node.signal(signal.SIGHUP)
    wait_for(lambda: node.status()["managed"]["control_plane"]["connected"], 3, "the reconnect")
    assert time.monotonic() - sent < 3


def test_mixed_capabilities(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1", "edge-2")
    node = start_node()
    lacking = fake_nodes("edge-2", capabilities=("routing", "managed", "reload"))
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    assert set(NAMES) <= set(node.status()["capabilities"])
    port = free_port()
    lua = json.loads((REPO / "examples" / "standalone" / "gateway-lua.json").read_text())
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["spec"]["plugins"] = lua["spec"]["plugins"]
    config["spec"]["lua_executor"] = lua["spec"]["lua_executor"]
    config["spec"]["plugin_root"] = str(REPO / "plugins" / "lua")
    config["spec"]["routes"][0]["plugin_ids"] = [lua["spec"]["plugins"][0]["id"]]
    cp.publish(set_id, config)
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the real node's ACK")
    lacking.no_snapshot(2.0)
    other = cp.node(set_id, "edge-2")
    assert (other["compatibility"], other["missing_capabilities"]) == ("incompatible", ["lua_plugins"])


def test_identity_rotation(cp: ControlPlane, start_node: Callable[..., ManagedNode], ca: TestCa, echo: Any) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    port = free_port()
    cp.publish(set_id, document(port, node.socket, [backend("echo-a", echo("echo-a").address)]))
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the first ACK")
    serial = lambda: cp.node(set_id, "edge-1")["certificate"]["serial"]  # noqa: E731
    first, pid = serial(), node.proc.pid
    failures: list[int] = []
    stop = threading.Event()

    def traffic() -> None:
        while not stop.is_set():
            try:
                code = httpx.get(f"http://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5).status_code
            except httpx.HTTPError:
                code = 0
            if code != 200:
                failures.append(code)

    loop = threading.Thread(target=traffic)
    loop.start()
    try:
        # SIGHUP: a new stream with the new serial, same process, no traffic gap.
        node.install(ca.issue_client(f"edge-1-r1-{time.monotonic_ns()}", ["zaaf://node/edge-1"]))
        node.signal(signal.SIGHUP)
        second = wait_for(lambda: serial() != first and serial(), 15, "the new serial after SIGHUP")
        assert node.proc.pid == pid
    finally:
        stop.set()
        loop.join()
    assert failures == []
    # A bad pair (another node id, or a key that does not match) is refused and the old one kept.
    node.install(ca.issue_client(f"edge-2-{time.monotonic_ns()}", ["zaaf://node/edge-2"]))
    node.signal(signal.SIGHUP)
    wait_for(lambda: any(e["code"] == "IDENTITY_CHANGED" for e in node.events("identity_reload_failed")), 15, "the refused re-read")
    good = ca.issue_client(f"edge-1-r2-{time.monotonic_ns()}", ["zaaf://node/edge-1"])
    node.cert_file.write_bytes(good.cert_file.read_bytes())
    node.key_file.write_bytes(ca.issue_client(f"edge-1-k-{time.monotonic_ns()}", ["zaaf://node/edge-1"]).key_file.read_bytes())
    node.signal(signal.SIGHUP)
    wait_for(lambda: any(e["code"] == "IDENTITY_INVALID" for e in node.events("identity_reload_failed")), 15, "the mismatched key")
    wait_for(lambda: cp.node(set_id, "edge-1")["connected"], 15, "the reconnect with the old pair")
    assert serial() == second
    # Without SIGHUP, the next reconnect uses the files on disk.
    node.install(good)
    cp.kill_distributor()
    cp.start_distributor()
    wait_for(lambda: serial() not in (first, second), 90, "the serial after a reconnect")


def test_no_secret_reaches_logs_status_api_or_database(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    canary = "zcanary" + format(time.monotonic_ns(), "x")
    port = free_port()
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["metadata"]["name"] = canary
    cp.publish(set_id, config)
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the ACK")
    key_pem = node.key_file.read_text().strip().splitlines()[1]
    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        tables = json.dumps(
            [conn.execute(f"SELECT * FROM {table}").fetchall() for table in ("node_status", "audit_log")], default=str
        )
    places = {
        "distributor log": cp.distributor_log(),
        "node stderr": node.log_path.read_text(),
        "/v1/status": json.dumps(node.status()),
        "/nodes": json.dumps(cp.nodes(set_id)),
        "node_status and audit_log": tables,
    }
    for place, text in places.items():
        assert canary not in text, place
        assert key_pem not in text and "PRIVATE KEY" not in text, place


def test_a_temporary_nack_from_a_real_node_is_resent_on_the_same_stream_until_it_acks(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], ca: TestCa, echo: Any
) -> None:
    """Owner decision D3 end to end, with a real node producing the temporary NACKs: a backend CA
    file that is a FIFO keeps the later prepare in `open()` past its 30 s deadline
    (`PREPARE_TIMEOUT`); while that prepare is stuck, every resend is `RELOAD_BUSY`. The distributor
    resends the same snapshot on the same stream after 1 s, then 2 s; once the file is readable,
    the next resend is ACKed. The active config keeps serving throughout."""
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    port = free_port()
    a = echo("echo-a")
    cp.publish(set_id, document(port, node.socket, [backend("echo-a", a.address)]))
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the first ACK")
    ca_path = node.dir / "upstream-ca.pem"
    os.mkfifo(ca_path, 0o600)
    tls = {"enabled": True, "ca_file": str(ca_path), "server_name": "echo.local"}
    cp.publish(set_id, document(port, node.socket, [backend("echo-a", a.address, tls=tls)]))
    snapshot_id = f"{set_id}/1/2"

    def results() -> list[dict[str, Any]]:
        return [e for e in cp.distributor_events("apply_result") if e["snapshot_id"] == snapshot_id]

    wait_for(lambda: any(r.get("error_codes") == ["PREPARE_TIMEOUT"] for r in results()), 60, "PREPARE_TIMEOUT")
    wait_for(lambda: any(r.get("error_codes") == ["RELOAD_BUSY"] for r in results()), 10, "a resend answered RELOAD_BUSY")
    assert upstream(port) == "echo-a"
    assert node.request("GET", "/health/ready")[0] == 200
    # Make the file readable for the next resend, then release the stuck prepare.
    held = node.dir / "stuck-ca.fifo"
    os.link(ca_path, held)
    staged = node.dir / "upstream-ca.new"
    staged.write_bytes(ca.ca_file.read_bytes())
    os.replace(staged, ca_path)
    descriptor = os.open(held, os.O_WRONLY | os.O_NONBLOCK)
    os.write(descriptor, ca.ca_file.read_bytes())
    os.close(descriptor)
    wait_for(lambda: converged(cp, set_id, "edge-1", 2), 30, "the ACK of a resend")
    answers = results()
    assert answers[0]["error_codes"] == ["PREPARE_TIMEOUT"]
    assert all(r["error_codes"] == ["RELOAD_BUSY"] for r in answers[1:-1]), answers
    assert answers[-1]["status"] == "ack"
    resends = sent(cp, snapshot_id)
    assert len(resends) == len(answers) >= 3
    # Each resend follows the NACK before it by 1 s, 2 s, 4 s ...
    for n, (nack, resend) in enumerate(zip(answers[:-1], resends[1:], strict=True)):
        waited = at(resend) - at(nack)
        assert 2**n - 0.05 <= waited <= 2**n + 1.0, (n, waited)
    # One stream throughout.
    assert len([e for e in cp.distributor_events("stream_opened") if e.get("node_id") == "edge-1"]) == 1
    assert [e for e in cp.distributor_events("stream_closed") if e.get("node_id") == "edge-1"] == []
    codes = [e.get("error_codes") for e in node.applied() if e["snapshot_id"] == snapshot_id]
    assert codes[0] == ["PREPARE_TIMEOUT"] and codes[-1] == [], codes


def test_a_not_ready_nack_is_resent_and_a_permanent_one_is_not(cp: ControlPlane, fake_nodes: Callable[..., FakeNode]) -> None:
    """D3 for the one temporary code a real node does not produce today, `NOT_READY` (spec §3.4):
    a fake node against the real distributor process. The NACKed snapshot comes again on the same
    stream after 1 s, then 2 s; an ACK ends it. A `GENERATION_STALE` NACK is never resent."""
    set_id = enrolled(cp, "edge-2")
    socket = str(private_dir("zgs-") / "admin.sock")
    fake = fake_nodes("edge-2")
    wait_for(lambda: cp.node(set_id, "edge-2")["connected"], 15, "the fake node")
    not_ready = pb.ApplyError(code="NOT_READY", pointer="", message="the gateway is not ready yet")
    cp.publish(set_id, document(free_port(), socket, [backend("echo-a", "127.0.0.1:9")]))
    first = fake.snapshot(timeout=10)
    fake.send(apply_result("edge-2", first, ack=False, errors=(not_ready,)))
    started = time.monotonic()
    again = fake.snapshot(timeout=5)
    assert again.revision == first.revision
    assert 0.9 <= time.monotonic() - started <= 2.0
    fake.send(apply_result("edge-2", again, ack=False, errors=(not_ready,)))
    started = time.monotonic()
    third = fake.snapshot(timeout=5)
    assert third.revision == first.revision
    assert 1.9 <= time.monotonic() - started <= 3.0
    fake.send(apply_result("edge-2", third))
    wait_for(lambda: cp.node(set_id, "edge-2")["converged"], 5, "the ACK")
    fake.no_snapshot(2.5)
    # A permanent code on the next revision: never sent again.
    stale = pb.ApplyError(code="GENERATION_STALE", pointer="", message="older than the active revision")
    cp.publish(set_id, document(free_port(), socket, [backend("echo-b", "127.0.0.1:9")]))
    second = fake.snapshot(timeout=10)
    fake.send(apply_result("edge-2", second, ack=False, errors=(stale,)))
    fake.no_snapshot(2.5)
    assert len(sent(cp, second.revision.snapshot_id)) == 1
    assert len([e for e in cp.distributor_events("stream_opened") if e.get("node_id") == "edge-2"]) == 1


def test_a_node_applies_the_response_cache_hot_and_flushes_it_while_managed(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    """The store, a `response_cache` policy and a resize are applied by the running node without a
    restart (same process, same control-plane stream), the enabled store serves a hit, the flush
    endpoint empties it on a managed node because it changes no configuration (a reload still does,
    and stays refused), and a document without the store removes it again."""
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    pid = node.proc.pid
    a = echo("echo-a")
    port = free_port()

    def cached(max_entries: int) -> dict[str, Any]:
        config = document(
            port, node.socket, [backend("echo-a", a.address)], response_cache_store={"max_entries": max_entries}
        )
        # The echo upstream says nothing about freshness, so the policy supplies it.
        config["spec"]["policies"] = [{"id": "cache", "kind": "response_cache", "ttl": {"default_seconds": 60}}]
        config["spec"]["routes"][0]["policy_ids"] = ["cache"]
        return config

    def flushes() -> list[str]:
        return node.events("cache_flushed")

    def streams() -> int:
        return len([e for e in cp.distributor_events("stream_opened") if e.get("node_id") == "edge-1"])

    # Before the first snapshot there is nothing to flush; the refusal writes no event.
    code, body = node.request("POST", "/v1/cache/flush")
    assert (code, body.get("code")) == (503, "not_ready")
    assert flushes() == []
    plain = document(port, node.socket, [backend("echo-a", a.address)])
    cp.publish(set_id, plain)
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the first ACK")
    assert node.status()["cache"] is None
    cp.publish(set_id, cached(100))
    wait_for(lambda: converged(cp, set_id, "edge-1", 2), 15, "the ACK that enables the cache")
    assert node.status()["cache"]["max_entries"] == 100
    # The store that was just enabled serves: a miss, then a hit.
    asked = [httpx.get(f"http://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5) for _ in range(2)]
    assert [r.status_code for r in asked] == [200, 200]
    assert "age" not in asked[0].headers and "age" in asked[1].headers
    assert node.status()["cache"]["entries"] == 1
    cp.publish(set_id, cached(50))
    wait_for(lambda: converged(cp, set_id, "edge-1", 3), 15, "the ACK that resizes the store")
    assert node.status()["cache"]["max_entries"] == 50
    code, body = node.request("POST", "/v1/cache/flush")
    assert code == 200 and body["flushed_entries"] == 1
    # The entry is unreachable at once; the janitor removes it a moment later.
    wait_for(lambda: node.status()["cache"]["entries"] == 0, 15, "the sweep after the flush")
    assert [(e["scope"], e["entries"]) for e in flushes()] == [("store", 1)]
    assert node.request("POST", "/v1/reload")[0] == 409
    # The first document without the store is a rollback target: it applies hot and leaves the cache dormant.
    cp.publish(set_id, plain)
    wait_for(lambda: converged(cp, set_id, "edge-1", 4), 15, "the ACK of the rollback")
    assert node.status()["cache"] is None
    # Never restarted: the same process, and the one control-plane stream it opened at the start.
    assert node.proc.poll() is None and node.proc.pid == pid
    assert streams() == 1
