"""C3a end to end (C3 spec §16.1 without the readiness-endpoint assertions, §16.4 and the no-secrets
proof): the real Admin API and distributor against PostgreSQL 17, one real `gatewayd --managed` and
fake nodes. One document has one listener port, so a test runs at most one real node on this host;
fake nodes stand in for the others and answer as the test tells them.

Runs in the control-plane venv (control-plane.yml); rust.yml and package.yml ignore it."""

from __future__ import annotations

import json
import socket
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, private_dir, wait_for
from fake_node import FakeNode, apply_result, hello, pb
from pgcluster import PgServer, postgres_17
from pki import TestCa
from upstreams import free_port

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


# --- helpers -------------------------------------------------------------------------------------


def register(cp: ControlPlane, node_id: str, set_id: str, *, canary: bool = False) -> None:
    response = cp.call("POST", "/node-identities", json={"node_id": node_id, "set_id": set_id, "canary": canary})
    assert response.status_code == 201, response.text


def set_policy(cp: ControlPlane, set_id: str, soak: int, limit: int | None = None) -> None:
    current = cp.call("GET", f"/deployment-sets/{set_id}/policy")
    response = cp.call("PUT", f"/deployment-sets/{set_id}/policy", json={"canary_soak_seconds": soak, "max_stale_seconds": limit},
                       headers={"If-Match": current.headers["ETag"]})
    assert response.status_code == 200, response.text


def token(cp: ControlPlane, subject: str, set_id: str, role: str) -> dict[str, str]:
    """Headers for `subject`, granted `role` on the set through the role-assignment API."""
    granted = cp.call("PUT", "/role-assignments", json={"subject": subject, "set_id": set_id, "role": role})
    assert granted.status_code == 200, granted.text
    assert cp.issuer is not None
    return {"Authorization": f"Bearer {cp.issuer.token(cp.key, subject, groups=[])}"}


def publish(cp: ControlPlane, set_id: str, config: dict[str, Any], *, mode: str | None = None,
            headers: dict[str, str] | None = None) -> httpx.Response:
    """Draft and validate as the admin; publish with `headers` (default: the admin), `rollout.mode`
    when `mode` is given."""
    draft = cp.call("GET", f"/deployment-sets/{set_id}/draft").json()
    put = cp.call("PUT", f"/deployment-sets/{set_id}/draft", json={"document": config}, headers={"If-Match": f'"{draft["version"]}"'})
    assert put.status_code == 200, put.text
    checked = cp.call("POST", f"/deployment-sets/{set_id}/draft/validate")
    assert checked.status_code == 200 and checked.json()["valid"], checked.text
    generation = cp.call("GET", f"/deployment-sets/{set_id}").json()["generation"]
    body: dict[str, Any] = {"draft_version": put.json()["version"]}
    if mode is not None:
        body["rollout"] = {"mode": mode}
    return cp.call("POST", f"/deployment-sets/{set_id}/publish", json=body, headers={"If-Match": f'"{generation}"', **(headers or {})})


def published(cp: ControlPlane, set_id: str, config: dict[str, Any], **options: Any) -> dict[str, Any]:
    response = publish(cp, set_id, config, **options)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def rollout(cp: ControlPlane, set_id: str, rollout_id: str) -> dict[str, Any]:
    response = cp.call("GET", f"/deployment-sets/{set_id}/rollouts/{rollout_id}")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def state(cp: ControlPlane, set_id: str, rollout_id: str) -> str:
    return str(rollout(cp, set_id, rollout_id)["state"])


def upstream(port: int) -> str:
    response = httpx.get(f"http://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5)
    assert response.status_code == 200, response.text
    return response.headers["x-upstream"]


def refuses(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except ConnectionRefusedError:
        return True
    return False


def converged(cp: ControlPlane, set_id: str, node_id: str, generation: int) -> bool:
    item = cp.node(set_id, node_id)
    return bool(item["converged"]) and item["active"]["generation"] == generation


def ack(node: FakeNode, node_id: str) -> pb.Snapshot:
    """The next snapshot, ACKed."""
    snapshot = node.snapshot(timeout=10)
    node.send(apply_result(node_id, snapshot))
    return snapshot


def nack(node: FakeNode, node_id: str, code: str, pointer: str = "") -> pb.Snapshot:
    snapshot = node.snapshot(timeout=10)
    node.send(apply_result(node_id, snapshot, ack=False, errors=(pb.ApplyError(code=code, pointer=pointer, message="m"),)))
    return snapshot


def resent_after(node: FakeNode, node_id: str, snapshot: pb.Snapshot, code: str) -> tuple[pb.Snapshot, float]:
    """NACK `snapshot` with the temporary `code`; the resent snapshot and the seconds from before the
    send to its arrival (a lower bound of the distributor's delay, however the test process stalls)."""
    before = time.monotonic()
    node.send(apply_result(node_id, snapshot, ack=False, errors=(pb.ApplyError(code=code, pointer="", message="m"),)))
    resent = node.snapshot(timeout=30)
    return resent, time.monotonic() - before


def gate_since(cp: ControlPlane, set_id: str, rollout_id: str) -> Any:
    return rollout(cp, set_id, rollout_id)["gate_since"]


def audit(cp: ControlPlane, action: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        return conn.execute("SELECT actor, role, result, details FROM audit_log WHERE action = %s ORDER BY id", (action,)).fetchall()


def last_sent(cp: ControlPlane, node_id: str) -> int | None:
    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        row = conn.execute("SELECT last_sent_generation FROM node_status WHERE node_id = %s", (node_id,)).fetchone()
    return row[0] if row else None


def fake_socket() -> str:
    return str(private_dir("zgr-") / "admin.sock")


# --- §16.1 ---------------------------------------------------------------------------------------


def test_a_canary_promotes_after_the_soak_and_the_defaults_follow(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-1", set_id)
    register(cp, "edge-c", set_id, canary=True)
    set_policy(cp, set_id, 3)
    node = start_node()
    canary = fake_nodes("edge-c")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    port = free_port()
    a, b = echo("echo-a"), echo("echo-b")

    # A first publish with a canary: the default gets nothing until promotion.
    first = published(cp, set_id, document(port, node.socket, [backend("echo-a", a.address)]))["rollout"]
    assert (first["mode"], first["state"], first["cohort_size"], first["soak_seconds"]) == ("canary", "canary", 1, 3)
    snapshot = canary.snapshot(timeout=5)
    assert snapshot.revision.generation == 1
    time.sleep(1.0)  # a window for a wrong offer to arrive, not a synchronization
    assert refuses(port), "no listener before the first snapshot"
    assert last_sent(cp, "edge-1") is None, "the default was offered nothing"
    assert node.request("GET", "/health/ready") == (503, {"ready": False, "reasons": ["no_snapshot"]})
    view = cp.nodes(set_id)
    items = {i["node_id"]: i for i in view["items"]}
    assert view["rollout"]["state"] == "canary" and view["summary"]["cohort"] == 1
    assert (items["edge-c"]["canary"], items["edge-c"]["cohort"], items["edge-c"]["desired"]["generation"]) == (True, True, 1)
    assert (items["edge-1"]["canary"], items["edge-1"]["cohort"], items["edge-1"]["desired"], items["edge-1"]["converged"]) == (False, False, None, False)
    canary.send(apply_result("edge-c", snapshot))
    acked = time.monotonic()
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 3 + 5 + 2 + 5, "the promotion to reach the default")
    assert time.monotonic() - acked >= 3, "not before the soak"
    assert upstream(port) == "echo-a"
    assert node.request("GET", "/health/ready")[0] == 200

    # A second publish: the default keeps serving the baseline during the soak. A long soak, so a
    # stalled test process cannot outlast it while the assertions on the baseline run.
    set_policy(cp, set_id, 10)
    second = published(cp, set_id, document(port, node.socket, [backend("echo-b", b.address)]))["rollout"]
    snapshot = canary.snapshot(timeout=5)
    canary.send(apply_result("edge-c", snapshot))
    acked = time.monotonic()
    wait_for(lambda: rollout(cp, set_id, second["id"])["gate_since"] is not None, 5, "the gate")
    detail = rollout(cp, set_id, second["id"])
    assert [(m["node_id"], m["on_target"], m["last_result"]["status"]) for m in detail["cohort"]] == [("edge-c", True, "ack")]
    assert detail["counts"] == {"on_target": 1, "on_baseline": 1, "other": 0, "none": 0}
    assert detail["baseline"]["generation"] == 1 and detail["promote_after"] is not None
    assert cp.nodes(set_id)["summary"]["generations"] == [
        {"epoch": 1, "generation": 2, "nodes": 1}, {"epoch": 1, "generation": 1, "nodes": 1},
    ]
    assert upstream(port) == "echo-a"
    wait_for(lambda: converged(cp, set_id, "edge-1", 2), 10 + 5 + 2 + 15, "the promotion")
    assert time.monotonic() - acked >= 10, "not before the soak (the 5 s and 2 s bounds are unit-tested with a clock)"
    assert upstream(port) == "echo-b"
    view = cp.nodes(set_id)
    assert (view["rollout"]["state"], view["summary"]["converged"], view["summary"]["cohort"]) == ("promoted", 2, 0)
    promotions = audit(cp, "rollout.promote")
    assert [(actor, role, result, d["automatic"], d["generation"]) for actor, role, result, d in promotions] == [
        ("system:distributor", None, "ok", True, 1), ("system:distributor", None, "ok", True, 2),
    ]


def test_a_canary_disconnect_during_the_soak_restarts_it(cp: ControlPlane, fake_nodes: Callable[..., FakeNode]) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-c", set_id, canary=True)
    register(cp, "edge-d", set_id)
    set_policy(cp, set_id, 10)
    canary, default = fake_nodes("edge-c"), fake_nodes("edge-d")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    rollout_id = published(cp, set_id, document(free_port(), fake_socket(), [backend("echo-a", "127.0.0.1:9")]))["rollout"]["id"]
    ack(canary, "edge-c")
    wait_for(lambda: rollout(cp, set_id, rollout_id)["gate_since"] is not None, 10, "the gate to open")
    canary.close()
    wait_for(lambda: rollout(cp, set_id, rollout_id)["gate_since"] is None, 10, "the gate to close")
    again = fake_nodes("edge-c")
    ack(again, "edge-c")
    reacked = time.monotonic()
    assert default.snapshot(timeout=30).revision.generation == 1
    assert time.monotonic() - reacked >= 10, "a full soak after the new ACK"
    assert state(cp, set_id, rollout_id) == "promoted"


def test_a_permanent_canary_nack_halts_and_a_forced_promotion_releases_it(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-1", set_id)
    register(cp, "edge-c", set_id, canary=True)
    set_policy(cp, set_id, 0)
    node = start_node()
    canary = fake_nodes("edge-c")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    port = free_port()
    a, b = echo("echo-a"), echo("echo-b")
    published(cp, set_id, document(port, node.socket, [backend("echo-a", a.address)]))
    ack(canary, "edge-c")
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "generation 1 everywhere")

    set_policy(cp, set_id, 3)
    rollout_id = published(cp, set_id, document(port, node.socket, [backend("echo-b", b.address)]))["rollout"]["id"]
    nack(canary, "edge-c", "ROUTE_INVALID", "/spec/routes/0")
    wait_for(lambda: state(cp, set_id, rollout_id) == "halted", 10, "the halt")
    time.sleep(4)  # a window past the 3 s soak in which nothing may be promoted
    assert gate_since(cp, set_id, rollout_id) is None, "the NACK keeps the gate closed"
    assert last_sent(cp, "edge-1") == 1
    assert upstream(port) == "echo-a"
    detail = rollout(cp, set_id, rollout_id)
    assert (detail["halted_by"], detail["halt_reason"]) == ("system:distributor", [{"node_id": "edge-c", "code": "ROUTE_INVALID", "pointer": "/spec/routes/0"}])
    [(actor, role, result, details)] = audit(cp, "rollout.halt")
    assert (actor, role, result, details["automatic"], details["node_id"], details["error_codes"]) == (
        "system:distributor", None, "ok", True, "edge-c", ["ROUTE_INVALID"],
    )

    url = f"/deployment-sets/{set_id}/rollouts/{rollout_id}/promote"
    publisher = token(cp, "pub", set_id, "publisher")
    denied = cp.call("POST", url, headers={**publisher, "If-Match": '"2"'})
    assert (denied.status_code, denied.json()["required_role"]) == (403, "admin")
    stale = cp.call("POST", url, headers={"If-Match": '"1"'})
    assert (stale.status_code, stale.json()["code"]) == (412, "version_conflict")
    forced = cp.call("POST", url, headers={"If-Match": '"2"'})
    assert (forced.status_code, forced.json()["state"]) == (200, "promoted")
    wait_for(lambda: converged(cp, set_id, "edge-1", 2), 15, "the forced promotion")
    assert upstream(port) == "echo-b"
    assert [(r[0], r[2], r[3].get("forced")) for r in audit(cp, "rollout.promote")] == [
        ("system:distributor", "ok", None), ("pub", "denied", None), ("root", "conflict", None), ("root", "ok", True),
    ]


def test_temporary_nacks_retry_and_restart_required_blocks_until_the_canary_restarts(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-1", set_id)
    register(cp, "edge-c", set_id, canary=True)
    set_policy(cp, set_id, 1)
    node = start_node()
    canary = fake_nodes("edge-c")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    a = echo("echo-a")
    first_port, second_port = free_port(), free_port()

    first = published(cp, set_id, document(first_port, node.socket, [backend("echo-a", a.address)]))["rollout"]["id"]
    # D3: resent after 1 s, then 2 s. Lower bounds are the rule under test; the upper bounds only
    # tell a retry from the 60 s cap (the exact delays are unit-tested), so a loaded host passes.
    resent, first_delay = resent_after(canary, "edge-c", canary.snapshot(timeout=10), "RELOAD_BUSY")
    resent, second_delay = resent_after(canary, "edge-c", resent, "RELOAD_BUSY")
    assert 0.9 <= first_delay <= 1 + 5, first_delay
    assert 1.9 <= second_delay <= 2 + 5, second_delay
    assert state(cp, set_id, first) == "canary", "temporary NACKs change no state, and nothing was ACKed"
    assert gate_since(cp, set_id, first) is None
    canary.send(apply_result("edge-c", resent))
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the promotion")

    # A listener change: the canary needs a restart.
    second = published(cp, set_id, document(second_port, node.socket, [backend("echo-a", a.address)]))["rollout"]["id"]
    nack(canary, "edge-c", "RESTART_REQUIRED", "/spec/listeners/0/address")
    wait_for(lambda: state(cp, set_id, second) == "blocked", 10, "blocked")
    assert audit(cp, "rollout.halt") == []
    time.sleep(2)  # a window in which a blocked rollout must stay blocked
    assert state(cp, set_id, second) == "blocked" and last_sent(cp, "edge-1") == 1
    assert gate_since(cp, set_id, second) is None
    canary.close()
    restarted = fake_nodes("edge-c")  # the restarted canary applies it
    ack(restarted, "edge-c")
    wait_for(lambda: state(cp, set_id, second) == "promoted", 15, "canary, then promoted")
    # The default now gets the listener change and NACKs it as in C2.
    wait_for(lambda: (cp.node(set_id, "edge-1")["last_result"] or {}).get("generation") == 2, 15, "the default's NACK")
    errors = cp.node(set_id, "edge-1")["last_result"]["errors"]
    assert [(e["code"], e["pointer"]) for e in errors] == [("RESTART_REQUIRED", "/spec/listeners/0/address")]
    assert upstream(first_port) == "echo-a"


def test_manual_halt_immediate_supersede_and_late_registration(cp: ControlPlane, fake_nodes: Callable[..., FakeNode]) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-c", set_id, canary=True)
    register(cp, "edge-d", set_id)
    set_policy(cp, set_id, 0)
    canary, default = fake_nodes("edge-c"), fake_nodes("edge-d")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    socket_path = fake_socket()

    def config(n: int) -> dict[str, Any]:
        return document(free_port(), socket_path, [backend(f"echo-{n}", "127.0.0.1:9")])

    published(cp, set_id, config(1))
    ack(canary, "edge-c")
    assert ack(default, "edge-d").revision.generation == 1

    # A manual halt during the soak: no promotion. The soak is long, so the halt always arrives in it.
    set_policy(cp, set_id, 10)
    publisher = token(cp, "pub", set_id, "publisher")
    second = published(cp, set_id, config(2))["rollout"]["id"]
    ack(canary, "edge-c")
    halted = cp.call("POST", f"/deployment-sets/{set_id}/rollouts/{second}/halt", headers={**publisher, "If-Match": '"1"'})
    assert (halted.status_code, halted.json()["state"], halted.json()["halt_reason"][0]["code"]) == (200, "halted", "MANUAL_HALT")
    default.no_snapshot(5.0)
    assert state(cp, set_id, second) == "halted"

    # `immediate`: an admin's call; every node gets it at once.
    refused = publish(cp, set_id, config(3), mode="immediate", headers=publisher)
    assert (refused.status_code, refused.json()["required_role"]) == (403, "admin")
    third = published(cp, set_id, config(3), mode="immediate")["rollout"]
    assert (third["mode"], third["state"]) == ("immediate", "promoted")
    assert (ack(canary, "edge-c").revision.generation, ack(default, "edge-d").revision.generation) == (3, 3)
    assert state(cp, set_id, second) == "superseded"

    # Supersede: the cohort is inherited, so an unflagged former canary still gets the new target.
    set_policy(cp, set_id, 300)
    fourth = published(cp, set_id, config(4))["rollout"]["id"]
    assert ack(canary, "edge-c").revision.generation == 4
    unflagged = cp.call("PUT", "/node-identities/edge-c", json={"set_id": set_id, "description": None, "canary": False})
    assert (unflagged.status_code, unflagged.json()["canary"]) == (200, False)
    fifth = published(cp, set_id, config(5))["rollout"]
    assert (fifth["state"], fifth["cohort_size"]) == ("canary", 1)
    assert ack(canary, "edge-c").revision.generation == 5
    assert state(cp, set_id, fourth) == "superseded"
    default.no_snapshot(1.0)
    assert last_sent(cp, "edge-d") == 3, "the defaults never get a superseded generation"

    # A node registered during the canary gets the baseline.
    register(cp, "edge-e", set_id)
    late = fake_nodes("edge-e")
    assert late.snapshot(timeout=10).revision.generation == 3

    # A set with no canary node rolls out at once.
    orders = cp.create_set("orders")
    register(cp, "edge-o", orders)
    lone = fake_nodes("edge-o")
    wait_for(lambda: cp.node(orders, "edge-o")["connected"], 15, "the node of orders")
    assert published(cp, orders, config(6))["rollout"]["state"] == "promoted"
    assert lone.snapshot(timeout=5).revision.generation == 1


# --- §16.4 and the no-secrets proof --------------------------------------------------------------


def test_a_rollback_reaches_every_node_at_once_and_no_secret_leaks(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-1", set_id)
    register(cp, "edge-c", set_id, canary=True)
    set_policy(cp, set_id, 0)
    node = start_node()
    canary = fake_nodes("edge-c")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    port = free_port()
    servers = {name: echo(name) for name in ("echo-a", "echo-b", "echo-c")}
    secret = "zcanary" + format(time.monotonic_ns(), "x")
    configs = []
    for n, name in enumerate(("echo-a", "echo-b"), start=1):
        config = document(port, node.socket, [backend(name, servers[name].address)])
        if n == 1:
            config["metadata"]["name"] = secret
        configs.append(config)
        published(cp, set_id, config)
        ack(canary, "edge-c")
        wait_for(lambda g=n: converged(cp, set_id, "edge-1", g), 15, f"generation {n} everywhere")
    set_policy(cp, set_id, 300)
    third = published(cp, set_id, document(port, node.socket, [backend("echo-c", servers["echo-c"].address)]))["rollout"]["id"]
    nack(canary, "edge-c", "ROUTE_INVALID")
    wait_for(lambda: state(cp, set_id, third) == "halted", 10, "the halted canary")
    draft_before = cp.call("GET", f"/deployment-sets/{set_id}/draft").json()

    admin = token(cp, "rb", set_id, "admin")  # a rollback skips the canary: admin only
    rolled = cp.call("POST", f"/deployment-sets/{set_id}/rollback", json={"generation": 1}, headers={**admin, "If-Match": '"3"'})
    assert rolled.status_code == 201, rolled.text
    body = rolled.json()
    first_sha = cp.call("GET", f"/deployment-sets/{set_id}/revisions/1").json()["content_sha256"]
    assert (body["generation"], body["kind"], body["rollback_of"], body["content_sha256"]) == (4, "rollback", 1, first_sha)
    assert (body["rollout"]["mode"], body["rollout"]["state"], body["draft_differs"]) == ("immediate", "promoted", True)
    assert ack(canary, "edge-c").revision.generation == 4
    wait_for(lambda: converged(cp, set_id, "edge-1", 4), 15, "the rollback everywhere")
    assert upstream(port) == "echo-a"
    assert state(cp, set_id, third) == "superseded"
    assert [r["generation"] for r in cp.call("GET", f"/deployment-sets/{set_id}/revisions").json()["items"]] == [4, 3, 2, 1]
    [(actor, _, result, details)] = audit(cp, "revision.rollback")
    assert (actor, result, details["rollback_of"], details["rollout_id"], details["superseded_rollout_id"]) == (
        "rb", "ok", 1, body["rollout"]["id"], third,
    )
    assert cp.call("GET", f"/deployment-sets/{set_id}/draft").json()["version"] == draft_before["version"], "the draft is untouched"

    # No secret: the canary string of generation 1 and the node's private key, anywhere.
    key_pem = node.key_file.read_text().strip().splitlines()[1]
    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        tables = json.dumps(
            [conn.execute(f"SELECT * FROM {table}").fetchall() for table in ("node_status", "rollouts", "audit_log")], default=str
        )
    places = {
        "distributor log": cp.distributor_log(),
        "api log": (cp.workdir / "api.stderr").read_text(),
        "node stderr": node.log_path.read_text(),
        "/v1/status": json.dumps(node.status()),
        "/nodes": json.dumps(cp.nodes(set_id)),
        "/rollouts": json.dumps([rollout(cp, set_id, r["id"]) for r in cp.call("GET", f"/deployment-sets/{set_id}/rollouts").json()["items"]]),
        "node_status, rollouts and audit_log": tables,
    }
    for place, text in places.items():
        assert secret not in text, place
        assert key_pem not in text and "PRIVATE KEY" not in text, place


def test_default_nodes_are_unready_on_the_readiness_endpoint_until_promotion(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    """C3 spec §16.1, §10.7: first publish on a fresh set with a canary. A default node binds no
    traffic listener, and its admin socket and the plain-HTTP readiness endpoint (`health.address`)
    both answer 503 `no_snapshot`, while `/health/live` stays 200; after the promotion both turn
    ready and the listener serves."""
    set_id = cp.create_set("first-canary")
    register(cp, "edge-1", set_id)
    register(cp, "edge-c", set_id, canary=True)
    set_policy(cp, set_id, 3)
    node = start_node()
    canary = fake_nodes("edge-c")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "both nodes connected")
    port = free_port()
    published(cp, set_id, document(port, node.socket, [backend("echo-a", echo("echo-a").address)]))
    target = canary.snapshot(timeout=5)
    time.sleep(1.0)  # a window for a wrong offer to arrive, not a synchronization
    unready = (503, {"ready": False, "reasons": ["no_snapshot"]})
    assert node.ready() == unready
    assert node.request("GET", "/health/ready") == unready
    live = httpx.get(f"http://{node.health_address}/health/live", timeout=5)
    assert (live.status_code, live.json()) == (200, {"live": True})
    assert refuses(port), "no listener before the promotion"
    canary.send(apply_result("edge-c", target))
    # Soak 3 s, the monitor's 5 s tick, delivery, then the first prepare and listener readiness.
    wait_for(lambda: node.ready()[0] == 200, 3 + 5 + 7 + 35, "promoted and ready")
    assert node.ready() == (200, {"ready": True})
    assert node.request("GET", "/health/ready")[0] == 200
    assert upstream(port) == "echo-a"
