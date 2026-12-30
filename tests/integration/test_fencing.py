"""Node-side checks of C2 (spec §5.4, §6) with a real `gatewayd --managed` and a fake control plane
that sends crafted snapshots, plus a fence through the real control plane."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import signal
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for
from fake_control_plane import PAYLOAD_FORMAT, SET_ID, FakeControlPlane, material, pb, snapshot
from pgcluster import PgServer, postgres_17
from pki import TestCa
from upstreams import EchoServer, free_port

__all__ = ["keep_logs_on_failure"]  # autouse: logs of a failed test are kept (control_plane.py)

ACK, NACK = pb.APPLY_STATUS_ACK, pb.APPLY_STATUS_NACK
OTHER_SET = "0b7c2f61-2f5e-4c0a-8a0e-5e1b9d7f3c42"


@pytest.fixture
def fake(ca: TestCa) -> Iterator[FakeControlPlane]:
    server = FakeControlPlane(ca, ca.issue("fake-cp", ["127.0.0.1"]))
    yield server
    server.stop()


@pytest.fixture
def node(ca: TestCa, fake: FakeControlPlane) -> Iterator[ManagedNode]:
    managed = ManagedNode(ca, "edge-1", fake.port)
    try:
        assert fake.hello().node_id == "edge-1"
        yield managed
    finally:
        managed.stop()


@pytest.fixture
def served(node: ManagedNode, fake: FakeControlPlane, echo: Any) -> tuple[ManagedNode, bytes, int]:
    """The node serving generation 1 (epoch 2) of a one-listener document."""
    port = free_port()
    data = json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address)])).encode()
    fake.send(snapshot(data, epoch=2, generation=5))
    assert fake.result().status == ACK
    return node, data, port


def get(port: int) -> httpx.Response:
    return httpx.get(f"http://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5)


def nack_code(fake: FakeControlPlane, message: pb.Snapshot) -> str:
    fake.send(message)
    result = fake.result()
    assert result.status == NACK, result
    return result.errors[0].code


def test_the_first_snapshot_is_applied_and_served(served: tuple[ManagedNode, bytes, int]) -> None:
    node, data, port = served
    assert get(port).status_code == 200
    status = node.status()
    assert status["managed"]["state"] == "active"
    assert status["managed"]["active"]["generation"] == 5
    assert status["config_sha256"] == hashlib.sha256(data).hexdigest()
    code, body = node.request("POST", "/v1/reload")
    assert (code, body["code"]) == (409, "MANAGED_MODE")


def test_fencing_rules_against_the_active_revision(served: tuple[ManagedNode, bytes, int], fake: FakeControlPlane) -> None:
    node, data, port = served
    other = json.loads(data)
    other["spec"]["limits"]["max_in_flight"] = 7
    other_bytes = json.dumps(other).encode()
    assert nack_code(fake, snapshot(data, epoch=2, generation=4)) == "GENERATION_STALE"
    assert nack_code(fake, snapshot(data, epoch=1, generation=9)) == "EPOCH_STALE"
    assert nack_code(fake, snapshot(other_bytes, epoch=2, generation=5)) == "GENERATION_CONFLICT"
    conflicts = wait_for(lambda: node.events("generation_conflict"), 10, "the generation_conflict event")  # the log line can land after the NACK
    assert conflicts[-1]["incoming_sha256"] == hashlib.sha256(other_bytes).hexdigest()
    assert nack_code(fake, snapshot(data, epoch=3, generation=1, set_id=OTHER_SET)) == "SOURCE_CHANGED"
    assert node.status()["managed"]["active"]["generation"] == 5
    # A higher epoch is accepted at a lower generation.
    fake.send(snapshot(other_bytes, epoch=3, generation=1))
    assert fake.result().status == ACK
    assert node.status()["managed"]["active"] == {
        "source_id": f"control-plane:{SET_ID}", "epoch": 3, "generation": 1,
        "snapshot_id": f"{SET_ID}/3/1", "payload_sha256": hashlib.sha256(other_bytes).hexdigest(),
    }
    assert get(port).status_code == 200


def test_a_duplicate_is_acked_without_a_reload(served: tuple[ManagedNode, bytes, int], fake: FakeControlPlane) -> None:
    node, data, _ = served
    reloads = lambda: re.findall(r'gatewayd_reload_total\{result="ok"\} (\d+)', node.metrics())  # noqa: E731
    before, reloaded = node.status(), reloads()
    fake.send(snapshot(data, epoch=2, generation=5))
    result = fake.result()
    assert (result.status, result.active_revision.generation) == (ACK, 5)
    after = node.status()
    assert (after["generation"], after["last_reload"]) == (before["generation"], before["last_reload"])
    assert reloads() == reloaded


def test_envelope_failures_are_nacked(served: tuple[ManagedNode, bytes, int], fake: FakeControlPlane) -> None:
    node, data, _ = served
    assert nack_code(fake, snapshot(data, epoch=2, generation=6, sha256=b"\x00" * 32)) == "PAYLOAD_DIGEST_MISMATCH"
    big = b" " * (4 * 1024 * 1024 + 1)
    assert nack_code(fake, snapshot(big, epoch=2, generation=6)) == "PAYLOAD_TOO_LARGE"
    assert nack_code(fake, snapshot(data, epoch=2, generation=6, required=("routing", "unknown_cap"))) == "CAPABILITY_MISSING"
    canary = "zcanary-secret-" + hashlib.sha256(b"c2").hexdigest()[:12]
    secret = material("s", canary.encode(), media_type="application/octet-stream")
    assert nack_code(fake, snapshot(data, epoch=2, generation=6, secrets=(secret,))) == "SECRET_UNREFERENCED"
    assert canary not in node.log_path.read_text()
    assert canary not in json.dumps(node.status())
    assert node.status()["managed"]["active"]["generation"] == 5


def test_bootstrap_owned_fields_are_ignored_with_a_warning(served: tuple[ManagedNode, bytes, int], fake: FakeControlPlane) -> None:
    """A live apply (`Reloader::new_managed`) of a snapshot whose admin socket and metrics address
    differ from the bootstrap: one `managed_field_ignored` warning per pointer, and both stay where
    the bootstrap put them (spec §3.5)."""
    node, data, port = served
    metrics_before = node.events("managed_started")[-1]["metrics_address"]
    assert node.events("managed_field_ignored") == []
    changed = json.loads(data)
    changed["spec"]["admin"]["socket_path"] = "/run/elsewhere/admin.sock"
    changed["spec"]["telemetry"]["metrics_address"] = "127.0.0.1:1"
    fake.send(snapshot(json.dumps(changed).encode(), epoch=2, generation=6))
    assert fake.result().status == ACK
    wait_for(lambda: len(node.events("managed_field_ignored")) >= 2, 5, "both warnings")
    ignored = node.events("managed_field_ignored")
    assert sorted(e["pointer"] for e in ignored) == ["/spec/admin/socket_path", "/spec/telemetry/metrics_address"]
    assert {e["level"] for e in ignored} == {"warn"}
    assert node.request("GET", "/health/ready")[0] == 200  # still on the bootstrap's socket
    assert node.status()["managed"]["active"]["generation"] == 6
    assert "gatewayd_managed_generation 6" in httpx.get(f"http://{metrics_before}/metrics", timeout=10).text
    assert get(port).status_code == 200


def test_a_bad_first_snapshot_is_nacked_and_the_node_keeps_waiting(node: ManagedNode, fake: FakeControlPlane, echo: Any) -> None:
    taken = EchoServer("busy")  # its port makes the listener unbindable
    try:
        busy_port = int(taken.address.rsplit(":", 1)[1])
        bad = json.dumps(document(busy_port, node.socket, [backend("echo-a", "127.0.0.1:9")])).encode()
        assert nack_code(fake, snapshot(bad, generation=1)) == "LISTENER_UNAVAILABLE"
    finally:
        taken.close()
    assert node.proc.poll() is None
    assert node.request("GET", "/health/ready") == (503, {"ready": False, "reasons": ["no_snapshot"]})
    port = free_port()
    good = json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address)])).encode()
    fake.send(snapshot(good, generation=2))
    assert fake.result().status == ACK
    wait_for(lambda: node.request("GET", "/health/ready")[0] == 200, 10, "readiness")


def test_hello_then_the_first_snapshot_and_an_ack_only_once_serving(ca: TestCa, fake: FakeControlPlane, echo: Any) -> None:
    """The whole success path (spec §3.3, §5.2): Hello, the first snapshot, serving, and the ACK
    only once every listener accepts; then `state: active` and `managed_connected` 1."""
    node = ManagedNode(ca, "edge-1", fake.port)
    try:
        hello = fake.hello()
        assert (hello.node_id, hello.deployment_set_id) == ("edge-1", "")
        assert list(hello.supported_payload_formats) == [PAYLOAD_FORMAT]
        assert list(hello.capabilities) == node.status()["capabilities"]
        assert "managed" in hello.capabilities
        assert re.fullmatch(r"\d+\.\d+\.\d+", hello.runtime_version), hello.runtime_version
        assert not hello.HasField("active_revision")
        wait_for(lambda: node.status()["managed"]["control_plane"]["connected"], 10, "connected")
        assert re.search(r"^gatewayd_managed_connected 1$", node.metrics(), re.M)
        port = free_port()
        data = json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address)])).encode()
        sent = snapshot(data, epoch=1, generation=1)
        fake.send(sent)
        result = fake.result()
        # The ACK left the node only after its readiness thread saw the listener accept.
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
        assert node.request("GET", "/health/ready") == (200, {"ready": True})
        assert (result.status, result.node_id, result.attempted_snapshot_id) == (ACK, "edge-1", f"{SET_ID}/1/1")
        assert result.active_revision == sent.revision
        names = [line.get("event") for line in node.lines()]
        acked = next(i for i, line in enumerate(node.lines()) if line.get("event") == "managed_apply" and line["status"] == "ack")
        assert names.index("ready") < acked
        managed = node.status()["managed"]
        assert (managed["state"], managed["deployment_set_id"], managed["active"]["snapshot_id"]) == ("active", SET_ID, f"{SET_ID}/1/1")
        assert managed["last_apply"]["status"] == "ack"
        text = node.metrics()
        for sample in ("gatewayd_managed_connected 1", "gatewayd_managed_epoch 1", "gatewayd_managed_generation 1",
                       'gatewayd_managed_apply_total{result="ack"} 1'):
            assert re.search(rf"^{re.escape(sample)}$", text, re.M), sample
        assert get(port).status_code == 200
    finally:
        node.stop()


# --- SIGTERM before serving (owner decision D2) ---------------------------------------------------


def blocking_ca_document(node: ManagedNode, port: int, echo: Any) -> tuple[bytes, Path]:
    """A document whose backend CA file is a FIFO: preparing it blocks in `open()` until a test
    opens the write end. `Snapshot::prepare` reads it after the probe sockets bound the listener,
    so a listener that accepts means the first prepare has reached it."""
    fifo = node.dir / "upstream-ca.pem"
    os.mkfifo(fifo, 0o600)
    tls = {"enabled": True, "ca_file": str(fifo), "server_name": "echo.local"}
    return json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address, tls=tls)])).encode(), fifo


def accepts(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def release(fifo: Path, data: bytes) -> bool:
    """Writes `data` to a reader blocked on `fifo`; False while no reader has it open."""
    try:
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    except OSError:  # ENXIO: nobody is reading yet
        return False
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return True


def test_sigterm_while_the_first_snapshot_prepares_exits_0_within_one_second(
    node: ManagedNode, fake: FakeControlPlane, echo: Any
) -> None:
    """Spec §3.3 step 4: until a snapshot is active, SIGTERM closes the stream and exits 0 within
    1 s, also while the first one is still being prepared (the prepare is abandoned)."""
    port = free_port()
    data, _ = blocking_ca_document(node, port, echo)
    fake.send(snapshot(data, generation=1))
    wait_for(lambda: accepts(port), 10, "the first prepare to bind its probe")
    assert node.status()["managed"]["state"] == "waiting_for_snapshot"
    sent = time.monotonic()
    node.signal(signal.SIGTERM)
    assert node.proc.wait(5) == 0
    assert time.monotonic() - sent <= 1.0
    with pytest.raises(queue.Empty):  # no ApplyResult for an abandoned prepare, not even late
        fake.results.get(timeout=0.5)
    assert not Path(node.socket).exists()
    assert not any(line.get("event") in ("starting", "ready") for line in node.lines())


# Where a SIGTERM around the hand-over lands (`managed.rs` `run`, `server.rs` `NoUpgradeShutdown`):
WAIT = "first-snapshot wait"  # before the hand-over: `wait_for_first` sees `stop`, exit 0
EARLY_STOP = "early stop"  # handed over, before Pingora's handler: `early_stop`, FastShutdown, exit 0
GRACEFUL = "Pingora graceful"  # Pingora's handler took it: GracefulTerminate, 55 s grace


def stop_branch(node: ManagedNode, port: int) -> str:
    """Sends SIGTERM and returns the branch that handled it, asserting what that branch must do.
    The two fast branches exit 0 within 1 s (spec §3.3 step 4); `starting` tells them apart. The
    graceful one is accepted only after the hand-over (`starting` logged) and only when Pingora
    really began its shutdown: listeners closed and readiness `shutting_down` while the process
    sits in the grace period. A node stuck anywhere else fails."""
    node.signal(signal.SIGTERM)
    try:
        code = node.proc.wait(1.0)
    except subprocess.TimeoutExpired:
        events = [line.get("event") for line in node.lines()]
        assert "starting" in events, f"{GRACEFUL}? alive 1 s after SIGTERM but never handed over: {events}"
        status, body = node.request("GET", "/health/ready")
        assert status == 503 and "shutting_down" in body.get("reasons", []), f"{GRACEFUL}: {status} {body}"
        assert not accepts(port), f"{GRACEFUL}: the listener still accepts"
        node.proc.kill()  # skip the 55 s grace period (a second signal is not watched any more)
        node.proc.wait(10)
        return GRACEFUL
    events = [line.get("event") for line in node.lines()]
    branch = EARLY_STOP if "starting" in events else WAIT
    assert code == 0, f"{branch}: exit {code}"
    return branch


def test_sigterm_once_pingora_started_is_kept(node: ManagedNode, fake: FakeControlPlane, echo: Any, record_property: Any) -> None:
    """D2, anchored on the node's own `starting` line (logged by the main thread after the
    hand-over, right before Pingora runs): the stop is never lost. It is either the early stop
    (exit 0 within 1 s) or Pingora's graceful shutdown; never the first-snapshot wait."""
    port = free_port()
    data = json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address)])).encode()
    fake.send(snapshot(data, generation=1))
    wait_for(lambda: node.events("starting"), 10, "the hand-over (`starting`)")
    branch = stop_branch(node, port)
    record_property("branch", branch)
    print(f"SIGTERM after `starting`: {branch}")
    assert branch in (EARLY_STOP, GRACEFUL), branch


def test_sigterm_once_serving_is_a_graceful_shutdown(node: ManagedNode, fake: FakeControlPlane, echo: Any) -> None:
    """D2, anchored on the first ACK (sent once `ready` is logged): Pingora's handler is registered,
    so SIGTERM is its graceful terminate, as in standalone."""
    port = free_port()
    data = json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address)])).encode()
    fake.send(snapshot(data, generation=1))
    assert fake.result().status == ACK
    assert node.events("ready")
    assert stop_branch(node, port) == GRACEFUL


@pytest.mark.parametrize("delay", [0.0, 0.002, 0.01])
def test_sigterm_at_the_hand_over_is_kept_on_either_side(
    node: ManagedNode, fake: FakeControlPlane, ca: TestCa, echo: Any, delay: float, record_property: Any
) -> None:
    """D2 probe for the early-stop branch, which no external anchor reaches deterministically: the
    window between `wait_for_first` taking the snapshot and Pingora registering its handler has no
    observable line. The first prepare is held on a FIFO CA file, released, and SIGTERM follows
    after `delay`. On macOS 2 ms and 10 ms land in the early stop; on a slower machine they may land
    on another side, which `stop_branch` checks just as strictly. The branch is recorded."""
    port = free_port()
    data, fifo = blocking_ca_document(node, port, echo)
    fake.send(snapshot(data, generation=1))
    wait_for(lambda: release(fifo, ca.ca_file.read_bytes()), 10, "the first prepare to read the CA file")
    if delay:
        time.sleep(delay)
    branch = stop_branch(node, port)
    record_property("branch", branch)
    print(f"SIGTERM {delay * 1000:g} ms after the release: {branch}")


# --- fence through the real control plane --------------------------------------------------------


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


def test_a_fence_moves_every_connected_node_to_the_new_epoch(pg: PgServer, tmp_path: Path, ca: TestCa, echo: Any) -> None:
    cp = ControlPlane(pg, tmp_path, ca)
    node = None
    try:
        set_id = cp.create_set("payments")
        cp.register("edge-1", set_id)
        node = ManagedNode(ca, "edge-1", cp.port)
        port = free_port()
        cp.publish(set_id, document(port, node.socket, [backend("echo-a", echo("echo-a").address)]))
        wait_for(lambda: cp.node(set_id, "edge-1")["converged"], 15, "convergence")
        fenced = cp.call("POST", f"/deployment-sets/{set_id}/fence")
        assert fenced.json()["epoch"] == 2
        wait_for(lambda: (cp.node(set_id, "edge-1")["active"] or {}).get("epoch") == 2, 15, "the new epoch")
        assert cp.nodes(set_id)["summary"]["converged"] == 1
        assert node.status()["managed"]["active"]["epoch"] == 2
        assert get(port).status_code == 200
    finally:
        if node is not None:
            node.stop()
        cp.stop()
