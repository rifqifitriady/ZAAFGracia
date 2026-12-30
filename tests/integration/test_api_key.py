"""End to end: a real `gatewayd --managed` checks API keys against the credential set it receives from the real
control plane (E2 spec 5, 7 and 10). A key created through the Admin API opens a route, a request without a key or
with a wrong one is refused with a challenge, a consumer without the scope is forbidden, the key never reaches the
upstream, and a revoked key stops working on the node within a few seconds. Functional bounds only."""

from __future__ import annotations

import base64
import json
import re
import secrets
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from cache_upstream import CacheUpstream
from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for
from pgcluster import PgServer, postgres_17
from pki import TestCa
from upstreams import free_port

__all__ = ["keep_logs_on_failure"]  # fixture

BOUND_SECONDS = 15  # a functional bound for a change to reach a node, not a measurement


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


def expiry() -> str:
    return (datetime.now(UTC) + timedelta(days=30)).isoformat()


class Keys:
    """The key set `partners` of one deployment set, and the calls that fill it."""

    def __init__(self, cp: ControlPlane, name: str = "payments", node_id: str = "edge-1") -> None:
        self.cp = cp
        self.set_id = cp.create_set(name)
        cp.register(node_id, self.set_id)
        self.base = f"/deployment-sets/{self.set_id}/key-sets"
        self.create("partners")

    def create(self, key_set: str) -> None:
        assert self.cp.call("POST", self.base, json={"id": key_set}).status_code == 201

    def consumer(self, consumer_id: str, scopes: list[str], key_set: str = "partners") -> None:
        response = self.cp.call("POST", f"{self.base}/{key_set}/consumers", json={"id": consumer_id, "scopes": scopes})
        assert response.status_code == 201, response.text

    def key(self, consumer_id: str, key_set: str = "partners") -> dict[str, Any]:
        response = self.cp.call("POST", f"{self.base}/{key_set}/credentials", json={"consumer": consumer_id, "expires_at": expiry()})
        assert response.status_code == 201, response.text
        return response.json()

    def revoke(self, credential_id: str, key_set: str = "partners") -> None:
        response = self.cp.call("POST", f"{self.base}/{key_set}/credentials/{credential_id}/revoke")
        assert response.status_code == 200, response.text


def keyed_document(node: ManagedNode, port: int, echo: Any, **policy: Any) -> dict[str, Any]:
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["metadata"]["name"] = "keys"
    config["spec"]["credential_sets"] = [{"id": "partners", "kind": "api_key", "max_stale_seconds": 600}]
    config["spec"]["policies"] = [
        {"id": "partners-key", "kind": "api_key", "credential_set": "partners", **policy},
        {"id": "orders-read", "kind": "authorization", "require": {"scopes_any": ["orders:read"]}},
    ]
    config["spec"]["routes"][0]["policy_ids"] = ["partners-key", "orders-read"]
    return config


def altered(key: str) -> str:
    """The same key with one character of its secret half changed: well formed, known lookup id, wrong secret."""
    at = len(key) - 10  # inside the secret half; the last character carries unused bits and may not take any value
    return key[:at] + ("A" if key[at] != "A" else "B") + key[at + 1 :]


def unknown() -> str:
    """A well formed key (right prefix and length) whose lookup id no credential has."""
    lookup, secret = secrets.token_bytes(10), secrets.token_bytes(32)
    text = base64.b32encode(lookup).decode().rstrip("=") + base64.b32encode(secret).decode().rstrip("=")
    return "zgk1_" + text


def get(port: int, key: str | None = None, header: str = "x-api-key") -> httpx.Response:
    headers = {"host": "api.localhost", **({header: key} if key is not None else {})}
    return httpx.get(f"http://127.0.0.1:{port}/api/orders", headers=headers, timeout=10)


def code(port: int, key: str | None = None) -> int:
    """The status a request gets, or 0 while the listener is not up yet."""
    try:
        return get(port, key).status_code
    except httpx.TransportError:
        return 0


def converged(cp: ControlPlane, set_id: str) -> bool:
    item = cp.node(set_id, "edge-1")
    return bool(item["converged"]) and any(c["result"] == "ack" for c in item["credentials"])


def test_a_key_opens_the_route_and_the_other_requests_are_refused(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    keys = Keys(cp)
    keys.consumer("acme", ["orders:read"])
    keys.consumer("other", ["orders:write"])
    acme, other = keys.key("acme"), keys.key("other")
    node, port = start_node(), free_port()
    cp.publish(keys.set_id, keyed_document(node, port, echo))
    wait_for(lambda: code(port, acme["key"]) == 200, BOUND_SECONDS, "the key to be accepted")

    allowed = get(port, acme["key"])
    sent = {name for name, _ in allowed.json()["headers"]}
    assert "x-api-key" not in sent, "the caller's key reached the upstream"
    assert not any(name.startswith("x-zaaf-auth") for name in sent), "an identity header was added without `identity.forward`"

    missing = get(port)
    assert missing.status_code == 401 and missing.headers["www-authenticate"] == 'ApiKey header="x-api-key"'
    wrong = get(port, altered(acme["key"]))
    assert wrong.status_code == 401 and wrong.headers["www-authenticate"] == 'ApiKey header="x-api-key"'
    stranger = get(port, unknown())
    assert stranger.status_code == 401 and stranger.headers["www-authenticate"] == 'ApiKey header="x-api-key"'
    assert get(port, "not-a-key").status_code == 401
    forbidden = get(port, other["key"])
    assert forbidden.status_code == 403 and "www-authenticate" not in forbidden.headers

    metrics = node.metrics()
    for outcome in ("ok", "rejected", "forbidden"):
        assert f'gatewayd_auth_total{{policy="partners-key",method="api_key",outcome="{outcome}"}}' in metrics, outcome
    assert acme["key"] not in metrics and other["key"] not in metrics


def test_the_identity_is_forwarded_only_when_asked_and_a_spoofed_one_is_removed(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    keys = Keys(cp)
    keys.consumer("acme", ["orders:read"])
    acme = keys.key("acme")
    node, port = start_node(), free_port()
    cp.publish(keys.set_id, keyed_document(node, port, echo, identity={"forward": True}, forward_credential=True))
    wait_for(lambda: code(port, acme["key"]) == 200, BOUND_SECONDS, "the key to be accepted")
    headers = dict(get(port, acme["key"]).json()["headers"])
    assert headers["x-zaaf-auth-method"] == "api_key" and headers["x-zaaf-auth-consumer"] == "api_key:acme"
    assert headers["x-zaaf-auth-scopes"] == "orders:read"
    assert headers["x-api-key"] == acme["key"], "`forward_credential: true` keeps the key header"
    spoofed = httpx.get(
        f"http://127.0.0.1:{port}/api/orders",
        headers={"host": "api.localhost", "x-api-key": acme["key"], "x-zaaf-auth-consumer": "admin"},
        timeout=10,
    )
    assert dict(spoofed.json()["headers"])["x-zaaf-auth-consumer"] == "api_key:acme"


def test_a_revoked_key_stops_working_on_the_node_and_the_control_plane_shows_the_node_current(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    keys = Keys(cp)
    keys.consumer("acme", ["orders:read"])
    acme = keys.key("acme")
    node, port = start_node(), free_port()
    cp.publish(keys.set_id, keyed_document(node, port, echo))
    wait_for(lambda: code(port, acme["key"]) == 200, BOUND_SECONDS, "the key to be accepted")
    wait_for(lambda: converged(cp, keys.set_id), BOUND_SECONDS, "the node's answer for the key set")
    status = node.status()["credentials"]
    assert [(c["key_set"], c["state"]) for c in status] == [("partners", "fresh")]

    keys.revoke(acme["id"])
    wait_for(lambda: code(port, acme["key"]) == 401, BOUND_SECONDS, "the revoked key to be refused")
    # The key set generation moved; the node acknowledged it (the control plane reports no lag).
    wait_for(lambda: cp.node(keys.set_id, "edge-1")["credentials"][0]["lag"] == 0, BOUND_SECONDS, "the node to report the new generation")
    # A new key for the same consumer works again, with no republish.
    again = keys.key("acme")
    wait_for(lambda: code(port, again["key"]) == 200, BOUND_SECONDS, "the new key to be accepted")
    assert get(port, acme["key"]).status_code == 401
    assert node.proc.poll() is None and len(node.events("managed_started")) == 1, "the node restarted"


def test_a_publish_naming_a_missing_key_set_is_refused(cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any) -> None:
    keys = Keys(cp)
    node, port = start_node(), free_port()
    config = keyed_document(node, port, echo)
    config["spec"]["credential_sets"][0]["id"] = "missing"
    config["spec"]["policies"][0]["credential_set"] = "missing"
    draft = cp.call("GET", f"/deployment-sets/{keys.set_id}/draft").json()
    put = cp.call("PUT", f"/deployment-sets/{keys.set_id}/draft", json={"document": config}, headers={"If-Match": f'"{draft["version"]}"'})
    assert put.status_code == 200, put.text
    assert cp.call("POST", f"/deployment-sets/{keys.set_id}/draft/validate").json()["valid"] is True
    generation = cp.call("GET", f"/deployment-sets/{keys.set_id}").json()["generation"]
    refused = cp.call(
        "POST", f"/deployment-sets/{keys.set_id}/publish", json={"draft_version": put.json()["version"]}, headers={"If-Match": f'"{generation}"'}
    )
    assert refused.status_code == 422 and refused.json()["code"] == "credential_set_unknown", refused.text


def sees(response: httpx.Response) -> set[str]:
    """The header names the upstream received, lower-cased, with `_` read as `-` as a CGI-style upstream would."""
    return {name.lower().replace("_", "-") for name, _ in response.json()["headers"]}


def test_other_spellings_of_the_key_header_do_not_reach_the_upstream_and_a_duplicate_is_refused(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    keys = Keys(cp)
    keys.consumer("acme", ["orders:read"])
    acme = keys.key("acme")
    node, port = start_node(), free_port()
    cp.publish(keys.set_id, keyed_document(node, port, echo))
    wait_for(lambda: code(port, acme["key"]) == 200, BOUND_SECONDS, "the key to be accepted")

    url = f"http://127.0.0.1:{port}/api/orders"
    # `_` is not `-`: these are other headers, and the gateway removes them (a CGI-style upstream would read them as the key header).
    for spellings in (["x_api_key"], ["X_API_KEY", "x_Api_key"]):
        headers = [("host", "api.localhost"), ("x-api-key", acme["key"]), *[(name, "decoy") for name in spellings]]
        response = httpx.get(url, headers=headers, timeout=10)
        assert response.status_code == 200, spellings
        assert "x-api-key" not in sees(response), f"a spelling of the key header reached the upstream: {spellings}"
        assert "decoy" not in response.text
    alone = httpx.get(url, headers=[("host", "api.localhost"), ("x_api_key", acme["key"])], timeout=10)
    assert alone.status_code == 401, "a key sent under another spelling is not the key header"
    for second in ("x-api-key", "X-Api-Key"):
        twice = httpx.get(url, headers=[("host", "api.localhost"), ("x-api-key", acme["key"]), (second, acme["key"])], timeout=10)
        assert twice.status_code == 401, "two lines of the key header are a refusal, never first wins"


OVERLAP_SECONDS = 20  # long enough for the rotation to reach the node well inside the overlap


def test_a_rotated_key_overlaps_the_old_one_until_the_overlap_ends(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    keys = Keys(cp)
    keys.consumer("acme", ["orders:read"])
    old = keys.key("acme")
    node, port = start_node(), free_port()
    cp.publish(keys.set_id, keyed_document(node, port, echo))
    wait_for(lambda: code(port, old["key"]) == 200, BOUND_SECONDS, "the key to be accepted")

    rotated_at = time.monotonic()
    response = cp.call("POST", f"{keys.base}/partners/credentials/{old['id']}/rotate", json={"overlap_seconds": OVERLAP_SECONDS})
    assert response.status_code == 201, response.text
    new = response.json()
    assert new["id"] != old["id"] and new["consumer"] == "acme"
    listed = {c["id"]: c for c in cp.call("GET", f"{keys.base}/partners/credentials").json()["credentials"]}
    assert listed[old["id"]]["replaced_by"] == new["id"]
    old_expiry = datetime.fromisoformat(listed[old["id"]]["expires_at"].replace("Z", "+00:00"))
    assert old_expiry <= datetime.now(UTC) + timedelta(seconds=OVERLAP_SECONDS), "the old key's expiry moved to the end of the overlap"

    wait_for(lambda: code(port, new["key"]) == 200, BOUND_SECONDS, "the rotated key to be accepted")
    assert time.monotonic() - rotated_at < OVERLAP_SECONDS - 1, "the rotation reached the node inside the overlap"
    assert code(port, old["key"]) == 200, "both keys work during the overlap"
    # No revoke: the old key stops by itself when the overlap ends, and the new one keeps working.
    wait_for(lambda: code(port, old["key"]) == 401, OVERLAP_SECONDS + BOUND_SECONDS, "the old key to be refused after the overlap")
    assert time.monotonic() - rotated_at >= OVERLAP_SECONDS - 1, "the old key was refused only once the overlap ended"
    assert code(port, new["key"]) == 200


def test_a_key_of_another_deployment_set_opens_nothing(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    payments = Keys(cp)
    payments.consumer("acme", ["orders:read"])
    key = payments.key("acme")
    billing = Keys(cp, "billing", "edge-2")
    billing.consumer("acme", ["orders:read"])
    own = billing.key("acme")
    first, second = start_node("edge-1"), start_node("edge-2")
    port_one, port_two = free_port(), free_port()
    cp.publish(payments.set_id, keyed_document(first, port_one, echo))
    cp.publish(billing.set_id, keyed_document(second, port_two, echo))
    wait_for(lambda: code(port_one, key["key"]) == 200, BOUND_SECONDS, "the key to be accepted by its own set")
    wait_for(lambda: code(port_two, own["key"]) == 200, BOUND_SECONDS, "the other set's key to be accepted by its own set")
    assert code(port_two, key["key"]) == 401, "a key of one deployment set was accepted by another"
    assert code(port_one, own["key"]) == 401


def test_a_node_restarted_while_the_control_plane_is_down_refuses_with_503_until_it_receives_its_keys(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    keys = Keys(cp)
    keys.consumer("acme", ["orders:read"])
    acme = keys.key("acme")
    node, port = start_node(), free_port()
    cp.publish(keys.set_id, keyed_document(node, port, echo))
    wait_for(lambda: code(port, acme["key"]) == 200, BOUND_SECONDS, "the key to be accepted")
    wait_for(lambda: converged(cp, keys.set_id), BOUND_SECONDS, "the node's answer for the key set")

    cp.halt()
    node.restart()
    # The configuration comes from the node's cache; the keys come only from the control plane, so a route that needs
    # them answers "unavailable", never "unknown key", and carries no hint of the key.
    wait_for(lambda: code(port, acme["key"]) == 503, 30, "the restarted node to serve from its cache")
    refused = get(port, acme["key"])
    assert refused.json()["code"] == "credentials_unavailable"
    assert acme["key"] not in refused.text
    keyless = get(port)
    assert keyless.status_code == 503 and keyless.json()["code"] == "credentials_unavailable"

    cp.start_distributor()
    cp.start_api()
    wait_for(lambda: code(port, acme["key"]) == 200, 60, "the node to receive its keys once the control plane is back")


def test_a_request_with_a_key_is_never_answered_from_the_response_cache(
    cp: ControlPlane, start_node: Callable[..., ManagedNode]
) -> None:
    """A key header is a credential: the response cache neither serves nor stores a keyed request, while a route
    without a key still uses the cache, so the test cannot pass because the cache is off."""
    keys = Keys(cp)
    keys.consumer("acme", ["orders:read"])
    acme = keys.key("acme")
    upstream = CacheUpstream()
    try:
        node, port = start_node(), free_port()
        config = keyed_document(node, port, lambda _name: upstream)
        config["spec"]["response_cache_store"] = {}
        config["spec"]["policies"].append({"id": "cache", "kind": "response_cache"})
        config["spec"]["routes"][0]["policy_ids"] = ["partners-key", "orders-read", "cache"]
        public = json.loads(json.dumps(config["spec"]["routes"][0]))
        public.update(id="open", policy_ids=["cache"])
        public["matches"][0]["path"]["value"] = "/open"
        config["spec"]["routes"].append(public)
        cp.publish(keys.set_id, config)
        wait_for(lambda: code(port, acme["key"]) == 200, BOUND_SECONDS, "the key to be accepted")
        before = upstream.count("/api/orders")
        for _ in range(3):
            assert get(port, acme["key"]).status_code == 200
        assert upstream.count("/api/orders") - before == 3, "every keyed request reaches the upstream"
        for _ in range(3):
            assert httpx.get(f"http://127.0.0.1:{port}/open/page", headers={"host": "api.localhost"}, timeout=10).status_code == 200
        assert upstream.count("/open/page") == 1, "a route without a key is served from the cache after the first request"
    finally:
        upstream.close()


def test_a_python_plugin_bound_to_a_keyed_route_never_receives_the_key_and_cannot_ask_for_it(
    cp: ControlPlane, ca: TestCa, echo: Any
) -> None:
    from plugin_servers import FakePlugin
    from test_python_plugin import python_plugin, with_python

    plugin = FakePlugin()
    node: ManagedNode | None = None
    try:
        keys = Keys(cp)
        keys.consumer("acme", ["orders:read"])
        acme = keys.key("acme")
        node = ManagedNode(ca, "edge-1", cp.port, start=False)
        node.edit_bootstrap(lambda doc: doc["files"]["allowed_roots"].append(plugin.directory))
        node.start()
        port = free_port()
        config = keyed_document(node, port, echo)
        with_python(config, plugin.socket, [python_plugin("p", input_headers=["x-user"])])
        cp.publish(keys.set_id, config)
        wait_for(lambda: code(port, acme["key"]) == 200, BOUND_SECONDS, "the key to be accepted")
        event = plugin.wait_event("execute")
        received = {name.lower() for name in event["headers"]}
        assert "x-api-key" not in received and acme["key"] not in json.dumps(event), "the plugin received the key"

        # A plugin can only be handed the headers it names, so naming the key header is refused before anything is published.
        asking = keyed_document(node, port, echo)
        with_python(asking, plugin.socket, [python_plugin("p", input_headers=["x-api-key"])])
        draft = cp.call("GET", f"/deployment-sets/{keys.set_id}/draft").json()
        put = cp.call("PUT", f"/deployment-sets/{keys.set_id}/draft", json={"document": asking}, headers={"If-Match": f'"{draft["version"]}"'})
        assert put.status_code == 200, put.text
        checked = cp.call("POST", f"/deployment-sets/{keys.set_id}/draft/validate").json()
        assert checked["valid"] is False, checked
        assert [(e["code"], e["pointer"]) for e in checked["errors"]] == [("INVALID_VALUE", "/spec/plugins/0/input_headers/0")], checked
    finally:
        plugin.stop()
        if node is not None:
            node.stop()


SEES_KEY = """return { before_upstream = function(ctx, config)
  local key, probe = 'no', 'no'
  for name, _ in pairs(ctx.headers) do
    local lowered = string.lower(name):gsub('_', '-')
    if lowered == 'x-api-key' then key = 'yes' end
    if lowered == 'x-probe' then probe = 'yes' end
  end
  return { request_header_mutations = {
    { op = 'set', name = 'x-plugin-saw-key', values = { key } },
    { op = 'set', name = 'x-plugin-saw-probe', values = { probe } },
  } } end }"""


def test_a_lua_plugin_bound_to_a_keyed_route_never_sees_the_key(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    """Lua plugin input carries every header that is not a credential, so a plugin that reports what it sees shows
    whether the key header was hidden from it. The same plugin sees an ordinary header, so it is not blind."""
    from test_lua import with_plugin, write_bundle

    keys = Keys(cp)
    keys.consumer("acme", ["orders:read"])
    acme = keys.key("acme")
    node, port = start_node(), free_port()
    write_bundle(node.dir / "bundles", "sees-key", SEES_KEY)
    config = with_plugin(keyed_document(node, port, echo), str(node.dir / "bundles"), "sees-key")
    cp.publish(keys.set_id, config)
    wait_for(lambda: code(port, acme["key"]) == 200, BOUND_SECONDS, "the key to be accepted")
    response = httpx.get(f"http://127.0.0.1:{port}/api/orders", headers={"host": "api.localhost", "x-api-key": acme["key"], "x-probe": "1"}, timeout=10)
    assert response.status_code == 200, response.text
    seen = dict(response.json()["headers"])
    assert seen["x-plugin-saw-probe"] == "yes", "the plugin did not run or sees no headers"
    assert seen["x-plugin-saw-key"] == "no", "the plugin saw the caller's key"
    assert "x-api-key" not in seen


def test_a_stale_key_set_refuses_with_503_unless_it_accepts_the_last_known_state_for_a_while(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    # Waits for the shortest staleness limit (120 s) to pass after the control plane went away: no way to shorten it.
    keys = Keys(cp)
    keys.create("legacy")
    for key_set in ("partners", "legacy"):
        keys.consumer("acme", ["orders:read"], key_set)
    strict, lenient = keys.key("acme"), keys.key("acme", "legacy")
    node, port = start_node(), free_port()
    config = keyed_document(node, port, echo)
    spec = config["spec"]
    spec["credential_sets"] = [
        {"id": "partners", "kind": "api_key", "max_stale_seconds": 120},
        {"id": "legacy", "kind": "api_key", "max_stale_seconds": 120, "when_stale": "accept_last_known", "stale_grace_seconds": 3600},
    ]
    spec["policies"].append({"id": "legacy-key", "kind": "api_key", "credential_set": "legacy", "header": "x-legacy-key"})
    second = json.loads(json.dumps(spec["routes"][0]))
    second.update(id="legacy", policy_ids=["legacy-key", "orders-read"])
    second["matches"][0]["path"]["value"] = "/legacy"
    spec["routes"].append(second)
    cp.publish(keys.set_id, config)

    def legacy() -> int:
        try:
            return httpx.get(
                f"http://127.0.0.1:{port}/legacy/orders", headers={"host": "api.localhost", "x-legacy-key": lenient["key"]}, timeout=10
            ).status_code
        except httpx.TransportError:
            return 0

    wait_for(lambda: code(port, strict["key"]) == 200 and legacy() == 200, BOUND_SECONDS, "both keys to be accepted")
    wait_for(lambda: converged(cp, keys.set_id), BOUND_SECONDS, "the node's answer for the key sets")
    def state(key_set: str) -> str:
        return next(c["state"] for c in node.status()["credentials"] if c["key_set"] == key_set)

    def accepted_stale() -> float:
        found = re.search(r'^gatewayd_credential_stale_accepts_total\{key_set="legacy"\} (\S+)$', node.metrics(), re.MULTILINE)
        assert found is not None, "the stale-accept counter is not exported"
        return float(found.group(1))

    assert accepted_stale() == 0
    cp.halt()
    wait_for(lambda: code(port, strict["key"]) == 503, 180, "the strict key set to go stale")
    assert get(port, strict["key"]).json()["code"] == "credentials_stale"
    # Each key set ages from the last message its own lane received, so `legacy` may still be fresh at this moment:
    # the node must report it stale before a 200 from it can mean anything.
    wait_for(lambda: state("legacy") == "stale", 60, "the legacy key set to go stale")
    assert legacy() == 200, "a key set that accepts the last known state serves through its grace"
    assert accepted_stale() >= 1, "the request was not served under the last known state"

    cp.start_distributor()
    cp.start_api()
    wait_for(lambda: code(port, strict["key"]) == 200, 60, "the node to be current again once the control plane is back")
