"""Python plugin servers on a managed node (C4 spec sections 12 and 15, "Managed (C4d)").

Node-side behaviour runs a real `gatewayd --managed` against the fake control plane of
`fake_control_plane.py` and a plugin server (the fake of `plugin_servers.py`, or the real server of
`real_plugin_server.py`); the rollout test uses the real control plane and PostgreSQL 17. The socket of a
plugin server must lie inside the node's `files.allowed_roots`, so every node here lists the directory of
its plugin server in the bootstrap file.

Runs in the control-plane venv (control-plane.yml); rust.yml and package.yml ignore it."""

from __future__ import annotations

import json
import signal
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

import managed_cache
from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for
from fake_control_plane import pb
from fake_node import FakeNode, hello
from managed_cache import Plane, apply, nodes, plane, served_and_cached
from pgcluster import PgServer, postgres_17
from pki import TestCa
from plugin_servers import FakePlugin
from real_plugin_server import RealPlugin
from test_python_plugin import CANARY, SET_TIER, python_plugin, upstream_values, with_python
from test_rollout import ack, published, register, rollout, set_policy, state
from upstreams import free_port

__all__ = ["keep_logs_on_failure", "nodes", "plane"]  # fixtures

ACK, NACK = pb.APPLY_STATUS_ACK, pb.APPLY_STATUS_NACK
REQUIRED = ("routing", "managed", "python_plugins")
HOST = {"host": "api.localhost"}
LIMIT = 1800


# ---- fixtures and helpers ------------------------------------------------------------------------


@pytest.fixture
def fake() -> Iterator[Callable[..., FakePlugin]]:
    started: list[FakePlugin] = []

    def make(**kwargs: Any) -> FakePlugin:
        plugin = FakePlugin(**kwargs)
        started.append(plugin)
        return plugin

    yield make
    for plugin in started:
        plugin.stop()


@pytest.fixture
def real() -> Iterator[Callable[..., RealPlugin]]:
    started: list[RealPlugin] = []

    def make(**kwargs: Any) -> RealPlugin:
        plugin = RealPlugin(**kwargs)
        started.append(plugin)
        return plugin

    yield make
    for plugin in started:
        plugin.stop()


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
def fake_nodes(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., FakeNode]]:
    opened: list[FakeNode] = []

    def connect(node_id: str) -> FakeNode:
        cert = ca.issue_client(f"{node_id}-{len(opened)}", [f"zaaf://node/{node_id}"])
        node = FakeNode(cp.port, ca.ca_file, cert.cert_file, cert.key_file, hello(node_id))
        opened.append(node)
        return node

    yield connect
    for node in opened:
        node.close()


def start_node(ca: TestCa, port: int, roots: list[str], node_id: str = "edge-1") -> ManagedNode:
    """A managed node whose bootstrap lists `roots` besides its own directory, the test CA and `plugins/`."""
    node = ManagedNode(ca, node_id, port, start=False)
    node.edit_bootstrap(lambda doc: doc["files"]["allowed_roots"].extend(roots))
    node.start()
    return node


def plugin_config(node: ManagedNode, port: int, upstream: str, socket_path: str, plugins: list[dict] | None = None, **server_extra: Any) -> dict:
    """A servable document for `node`: `/api` bound to the plugins of `with_python`, `/plain` unbound."""
    config = document(port, node.socket, [backend("echo-a", upstream)])
    return with_python(config, socket_path, plugins, **server_extra)


def payload(config: dict) -> bytes:
    return json.dumps(config).encode()


def errors(result: Any) -> list[tuple[str, str]]:
    return [(e.code, e.pointer) for e in result.errors]


def get(port: int, path: str = "/api/x", **headers: str) -> httpx.Response:
    return httpx.get(f"http://127.0.0.1:{port}{path}", headers={**HOST, **headers}, timeout=10)


# ---- accepted and refused snapshots ----------------------------------------------------------------


def test_a_managed_node_calls_the_real_plugin_server_a_snapshot_names(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, real: Callable[..., RealPlugin]
) -> None:
    plugin = real()
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port = free_port()
    stamp = python_plugin("stamp", plugin="add-header", config={"value": "managed"}, input_headers=[], owned_headers=["x-gateway"])
    config = plugin_config(node, port, echo("echo-a").address, plugin.socket, [stamp])
    assert plane().hello().node_id == "edge-1"
    result = apply(plane(), payload(config), 1, required=REQUIRED)
    assert result.status == ACK, errors(result)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    response = get(port, **{"x-gateway": "spoofed"})
    assert response.status_code == 200
    assert upstream_values(response, "x-gateway") == ["managed"]
    [row] = node.status()["python_plugins"]
    assert (row["id"], row["state"], row["circuit"]) == ("enrich", "connected", "closed")
    assert plugin.socket not in json.dumps(node.status()), "the status names no socket path"
    assert 'gatewayd_plugin_server_up{server="enrich"} 1' in node.metrics()


def test_a_socket_outside_the_allowed_roots_is_refused_without_touching_the_server(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    node = start_node(ca, plane.port, [])  # the directory of the plugin server is not a root
    nodes.append(node)
    config = plugin_config(node, free_port(), echo("echo-a").address, plugin.socket)
    assert plane().hello().node_id == "edge-1"
    result = apply(plane(), payload(config), 1, required=REQUIRED)
    assert result.status == NACK
    assert errors(result) == [("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")]
    assert plugin.socket not in result.errors[0].message, "a refusal never names the path"
    assert [e for e in plugin.settled() if e["event"] in ("describe", "execute")] == [], "the server was never asked"
    assert node.proc.poll() is None
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})


def test_the_nodes_own_admin_socket_is_refused_as_a_plugin_socket_by_name_and_through_a_symlink(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    """By its own name the document is refused as a conflict of two addresses. A spelling that differs (a symlink in
    an allowed root) passes that check; only the denial of the admin socket stops it, and that denial is built from
    the canonical form of the file, which exists because the node binds its admin socket before it applies any
    snapshot. A change of that order would let this one through."""
    plugin = fake()
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port, upstream = free_port(), echo("echo-a").address
    assert plane().hello().node_id == "edge-1"
    by_name = apply(plane(), payload(plugin_config(node, port, upstream, node.socket)), 1, required=REQUIRED)
    assert (by_name.status, errors(by_name)) == (NACK, [("ADDRESS_CONFLICT", "/spec/plugin_servers/0/socket_path")])
    link = Path(plugin.directory) / "admin-link.sock"
    link.symlink_to(node.socket)
    through_link = apply(plane(), payload(plugin_config(node, port, upstream, str(link))), 2, required=REQUIRED)
    assert (through_link.status, errors(through_link)) == (NACK, [("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")])
    assert node.socket not in through_link.errors[0].message, "a refusal never names the path"
    assert node.proc.poll() is None
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})


def test_the_first_snapshot_binding_a_missing_plugin_is_refused_and_the_node_keeps_waiting(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake(plugins=("other",))
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port, upstream = free_port(), echo("echo-a").address
    assert plane().hello().node_id == "edge-1"
    result = apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket)), 1, required=REQUIRED)
    assert (result.status, errors(result)) == (NACK, [("PLUGIN_INVALID", "/spec/plugins/0/plugin")])
    assert node.proc.poll() is None
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})
    fixed = plugin_config(node, port, upstream, plugin.socket, [python_plugin("p", plugin="other")])
    assert apply(plane(), payload(fixed), 2, required=REQUIRED).status == ACK
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")


def test_an_unreachable_server_refuses_a_fail_closed_snapshot_and_only_warns_for_a_fail_open_one(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    plugin.kill()
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port, upstream = free_port(), echo("echo-a").address
    assert plane().hello().node_id == "edge-1"
    closed = apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket)), 1, required=REQUIRED)
    assert (closed.status, errors(closed)) == (NACK, [("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")])
    assert plugin.socket not in closed.errors[0].message
    optional = [python_plugin("p", failure_mode="open")]
    opened = apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket, optional)), 2, required=REQUIRED)
    assert opened.status == ACK, errors(opened)
    wait_for(lambda: node.events("plugin_server_unverified"), 10, "the unverified warning")
    response = get(port, **{"x-tier": "admin"})
    assert response.status_code == 200
    assert upstream_values(response, "x-tier") == [], "the owned header never survives a bypass"


def test_a_later_snapshot_binding_a_missing_plugin_keeps_the_active_generation(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port, upstream = free_port(), echo("echo-a").address
    assert plane().hello().node_id == "edge-1"
    assert apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket)), 1, required=REQUIRED).status == ACK
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    generation = node.status()["generation"]
    ghost = plugin_config(node, port, upstream, plugin.socket, [python_plugin("p", plugin="ghost")])
    result = apply(plane(), payload(ghost), 2, required=REQUIRED)
    assert (result.status, errors(result)) == (NACK, [("PLUGIN_INVALID", "/spec/plugins/0/plugin")])
    assert node.status()["generation"] == generation
    assert upstream_values(get(port), "x-tier") == ["gold"], "generation 1 still serves, through the plugin"


def test_an_unchanged_server_is_not_asked_again_and_may_be_down_at_the_next_snapshot(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port, upstream = free_port(), echo("echo-a").address
    assert plane().hello().node_id == "edge-1"
    assert apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket)), 1, required=REQUIRED).status == ACK
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    plugin.settled()
    slower = plugin_config(node, port, upstream, plugin.socket, [python_plugin("p", deadline_ms=300)])
    assert apply(plane(), payload(slower), 2, required=REQUIRED).status == ACK
    assert [e for e in plugin.settled() if e["event"] == "describe"] == [], "a deadline change needs no new handshake"
    plugin.kill()
    slowest = plugin_config(node, port, upstream, plugin.socket, [python_plugin("p", deadline_ms=400)])
    result = apply(plane(), payload(slowest), 3, required=REQUIRED)
    assert result.status == ACK, errors(result)  # D7: the server is down, its definition did not change


# ---- the staleness gate, restarts and outages ------------------------------------------------------


def test_a_stale_node_calls_no_plugin(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    """Row 1a of the request order: the gate closes before any plugin work, so the fake sees no call."""
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port = free_port()
    config = plugin_config(node, port, echo("echo-a").address, plugin.socket)
    served_and_cached(node, plane, payload(config), max_stale_seconds=LIMIT, required=REQUIRED)
    node.stop()
    plane.down()
    managed_cache.set_contact(node.cache_dir, LIMIT - 45)  # stale 45 s after the start: room for a slow runner
    node.start()
    wait_for(lambda: node.ready()[0] == 200, 20, "ready from the cache")
    assert upstream_values(get(port), "x-tier") == ["gold"], "fresh: the plugin runs"
    wait_for(lambda: get(port).status_code == 503, 75, "config_stale")
    plugin.settled()
    for _ in range(5):
        response = get(port)
        assert (response.status_code, response.json()["code"]) == (503, "config_stale")
    assert [e for e in plugin.settled() if e["event"] == "execute"] == [], "a stale node never calls the plugin"


def test_an_offline_restart_waits_for_the_plugin_server_and_serves_from_the_cache_once_it_is_back(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    """C3b's cache path runs the same handshake as any snapshot. A server that is down at that moment is
    not an exit: the node logs `cache_apply_failed`, keeps waiting and applies the cache on SIGHUP."""
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port = free_port()
    config = plugin_config(node, port, echo("echo-a").address, plugin.socket)
    served_and_cached(node, plane, payload(config), required=REQUIRED)
    node.stop()
    plane.down()
    plugin.kill()
    node.start()
    wait_for(lambda: node.events("cache_apply_failed"), 30, "cache_apply_failed")
    assert node.events("cache_apply_failed")[-1]["error_codes"] == ["PLUGIN_UNAVAILABLE"]
    assert node.proc.poll() is None, "the node waits; it does not exit"
    assert node.ready()[0] == 503
    plugin.restart()
    plugin.command(f"mutate {SET_TIER}")
    node.signal(signal.SIGHUP)
    wait_for(lambda: node.ready()[0] == 200, 30, "ready from the cache after SIGHUP")
    assert upstream_values(get(port), "x-tier") == ["gold"]


def test_a_control_plane_outage_leaves_the_plugin_path_alone(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port = free_port()
    config = plugin_config(node, port, echo("echo-a").address, plugin.socket)
    served_and_cached(node, plane, payload(config), required=REQUIRED)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    plane.down()
    wait_for(lambda: "gatewayd_managed_connected 0" in node.metrics(), 60, "disconnected")
    plugin.drain()
    assert upstream_values(get(port), "x-tier") == ["gold"]
    plugin.wait_event("execute", 5)
    assert 'gatewayd_plugin_server_up{server="enrich"} 1' in node.metrics()
    assert node.ready()[0] == 200


def test_a_plugin_server_outage_leaves_the_control_plane_stream_and_readiness_alone(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port = free_port()
    config = plugin_config(node, port, echo("echo-a").address, plugin.socket)
    served_and_cached(node, plane, payload(config), required=REQUIRED)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    plugin.kill()
    wait_for(lambda: get(port).status_code == 503, 10, "the fail-closed route refuses")
    assert get(port, "/plain/x").status_code == 200, "a route without a binding is unaffected"
    assert "gatewayd_managed_connected 1" in node.metrics()
    assert node.ready()[0] == 200


def test_no_surface_of_a_managed_node_carries_a_value_from_a_plugin_config(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, real: Callable[..., RealPlugin]
) -> None:
    """A plugin config is operator data and may be sensitive. Whether the snapshot is accepted, refused with
    PLUGIN_INVALID, or fails to apply from the cache, the value reaches the plugin and nothing else: not the
    node's status, its metrics, its access and operational log, nor the reason of a NACK."""
    plugin = real()
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port, upstream = free_port(), echo("echo-a").address
    assert plane().hello().node_id == "edge-1"

    def stamp(value: str) -> list[dict]:
        return [python_plugin("stamp", plugin="add-header", config={"value": value}, input_headers=[], owned_headers=["x-gateway"])]

    def surfaces() -> str:
        return node.log_path.read_text() + node.metrics() + json.dumps(node.status())

    # Refused: the value is longer than the plugin's schema allows (128), the case where a schema message would quote it.
    refused = apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket, stamp(CANARY * 8))), 1, required=REQUIRED)
    assert (refused.status, [e.code for e in refused.errors]) == (NACK, ["PLUGIN_INVALID"])
    assert CANARY not in " ".join(e.message + e.pointer for e in refused.errors), "the reason of a NACK never quotes the value"
    assert CANARY not in surfaces()

    # Accepted: the value goes to the upstream header the plugin sets, and to no gateway surface.
    accepted = apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket, stamp(CANARY))), 2, required=REQUIRED)
    assert accepted.status == ACK, errors(accepted)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    response = get(port)
    assert upstream_values(response, "x-gateway") == [CANARY], "the plugin did receive its config"
    # The access log is written by a background thread: wait for this request's entry, so that the check
    # below cannot pass on a log that does not hold it yet.
    request_id = response.headers["x-request-id"]
    wait_for(lambda: f'"request_id":"{request_id}"' in node.log_path.read_text(), 10, "this request's access entry")
    assert CANARY not in surfaces()

    # Failed from the cache: the server is down when the node restarts without a control plane.
    wait_for(lambda: (node.cache_dir / managed_cache.SNAPSHOT).exists(), 10, "snapshot.v1")
    node.stop()
    plane.down()
    plugin.kill()
    node.start()
    wait_for(lambda: node.events("cache_apply_failed"), 30, "cache_apply_failed")
    assert CANARY not in surfaces()


# ---- rollout (real control plane) -------------------------------------------------------------------


def test_a_canary_whose_plugin_server_lacks_the_plugin_halts_the_rollout(
    cp: ControlPlane, ca: TestCa, fake_nodes: Callable[..., FakeNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()  # serves the plugin "enrich" only
    set_id = cp.create_set("plugins")
    register(cp, "edge-c", set_id, canary=True)
    register(cp, "edge-1", set_id)
    set_policy(cp, set_id, 0)
    canary = start_node(ca, cp.port, [plugin.directory], node_id="edge-c")
    try:
        default = fake_nodes("edge-1")
        wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
        port, upstream = free_port(), echo("echo-a").address
        published(cp, set_id, document(port, canary.socket, [backend("echo-a", upstream)]))
        ack(default, "edge-1")
        wait_for(lambda: cp.node(set_id, "edge-c")["converged"], 15, "generation 1 on the canary")
        node_generation = canary.status()["generation"]
        set_policy(cp, set_id, 3)
        ghost = plugin_config(canary, port, upstream, plugin.socket, [python_plugin("p", plugin="ghost")])
        rollout_id = published(cp, set_id, ghost)["rollout"]["id"]
        wait_for(lambda: state(cp, set_id, rollout_id) == "halted", 15, "the halt")
        detail = rollout(cp, set_id, rollout_id)
        assert detail["halt_reason"] == [{"node_id": "edge-c", "code": "PLUGIN_INVALID", "pointer": "/spec/plugins/0/plugin"}]
        assert cp.node(set_id, "edge-c")["active"]["generation"] == 1, "the canary's active generation is still 1"
        assert canary.status()["generation"] == node_generation, "the node did not apply the refused snapshot"
        assert get(port).status_code == 200, "the canary keeps serving generation 1"
        assert cp.node(set_id, "edge-1")["active"]["generation"] == 1, "the default cohort stays on generation 1"
        default.no_snapshot(2)  # and it was never sent generation 2
    finally:
        canary.stop()
