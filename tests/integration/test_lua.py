"""Lua header plugins through the real gateway (spec V5, section 4.4)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from conftest import REPO, backend, gatewayd_bin, make_config

# The JWKS fixtures and helpers of the V4 policy tests (spec V4, section 3).
from test_policy import get, jwks, jwt_policy, signing_key, trust, wait_for  # noqa: F401

HOST = {"host": "api.localhost"}

MANIFEST = {
    "version": "0.1.0",
    "sdk_version": "gateway.lua/v1",
    "entrypoint": "plugin.lua",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "limits": {"max_instructions": 100000, "max_memory_bytes": 8388608, "max_execution_ms": 10},
    "config_schema": {"type": "object"},
}

# Ends only at the 10 ms deadline: each iteration is a few VM instructions
# around a large C call, so a call holds its worker for the whole budget.
SLOW = "return { before_upstream = function() while true do local s = string.rep('x', 65536) end end }"


def write_bundle(root: Path, bundle_id: str, script: str) -> None:
    directory = root / bundle_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.json").write_text(json.dumps({"id": bundle_id, **MANIFEST}))
    (directory / "plugin.lua").write_text(script)


def set_header(name: str, value: str) -> str:
    return (
        "return { before_upstream = function(ctx, config) return { request_header_mutations = "
        f"{{ {{ op = 'set', name = '{name}', values = {{ '{value}' }} }} }} }} end }}"
    )


def with_plugin(
    config: dict,
    plugin_root: str,
    bundle_id: str,
    plugin_config: dict | None = None,
    executor: dict | None = None,
) -> dict:
    """Binds plugin `p` (bundle `bundle_id`) to the config's `api` route and
    adds a second route, `/plain`, without plugins."""
    spec = config["spec"]
    spec["plugins"] = [{"id": "p", "bundle": bundle_id, "config": plugin_config or {}}]
    spec["plugin_root"] = plugin_root
    spec["lua_executor"] = executor or {"threads": 2, "queue_capacity": 64, "queue_timeout_ms": 1000}
    spec["routes"][0]["plugin_ids"] = ["p"]
    plain = json.loads(json.dumps(spec["routes"][0]))
    plain.update(id="plain", plugin_ids=[])
    plain["matches"][0]["path"]["value"] = "/plain"
    spec["routes"].append(plain)
    return config


def upstream_headers(response: httpx.Response) -> list[list[str]]:
    return response.json()["headers"]


def test_repository_add_header_bundle_sets_the_header(start_gateway, echo, port):
    up = echo()
    config = with_plugin(
        make_config(port, [backend("echo", up.address)]),
        str(REPO / "plugins" / "lua"),
        "add-header",
        {"value": "e2e"},
    )
    gw = start_gateway(config)
    r = httpx.get(
        f"{gw.url}/api/x?q=1",
        headers={**HOST, "x-gateway": "spoofed", "authorization": "Bearer t"},
    )
    assert r.status_code == 200
    headers = upstream_headers(r)
    assert [v for k, v in headers if k == "x-gateway"] == ["e2e"]
    # The plugin cannot see credentials, but they still reach the upstream.
    assert ["authorization", "Bearer t"] in headers


def test_relative_plugin_root_is_resolved_against_the_config_file(start_gateway, echo, port, tmp_path):
    write_bundle(tmp_path / "bundles", "tag", set_header("x-tag", "relative"))
    up = echo()
    gw = start_gateway(with_plugin(make_config(port, [backend("echo", up.address)]), "bundles", "tag"))
    r = httpx.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 200
    assert ["x-tag", "relative"] in upstream_headers(r)


# Echoes what the plugin sees into upstream headers (E1b spec section 7).
SEEN = """return { before_upstream = function(ctx, config)
  local version = ctx.headers['api-version']
  return { request_header_mutations = {
    { op = 'set', name = 'x-seen-path', values = { ctx.path } },
    { op = 'set', name = 'x-seen-version', values = { version and version[1] or 'none' } },
    { op = 'set', name = 'x-seen-auth', values = { ctx.headers['authorization'] and 'yes' or 'no' } },
    { op = 'set', name = 'x-from-plugin', values = { 'p' } },
  } } end }"""


def test_plugins_see_the_effective_path_and_the_modified_headers(start_gateway, echo, port, tmp_path):
    write_bundle(tmp_path / "bundles", "seen", SEEN)
    config = with_plugin(make_config(port, [backend("echo", echo().address)]), "bundles", "seen")
    # `x-from-plugin` is removed by the filter, which runs first: the plugin's own set still lands.
    config["spec"]["routes"][0]["filters"] = [
        {"type": "url_rewrite", "path": {"type": "replace_prefix_match", "value": "/internal"}},
        {"type": "request_header_modifier", "set": [{"name": "api-version", "value": "2"}], "remove": ["x-from-plugin"]},
    ]
    gw = start_gateway(config)
    r = httpx.get(f"{gw.url}/api/orders/7?q=1", headers={**HOST, "api-version": "1", "authorization": "Bearer t"})
    assert r.status_code == 200
    seen = {k: v for k, v in upstream_headers(r)}
    # The effective path (no query) and the header as the filter set it.
    assert seen["x-seen-path"] == "/internal/orders/7"
    assert seen["x-seen-version"] == "2"
    # Credentials stay hidden from the plugin and still reach the upstream.
    assert seen["x-seen-auth"] == "no" and seen["authorization"] == "Bearer t"
    # The plugin's mutations apply after the filter's operations.
    assert seen["x-from-plugin"] == "p"
    assert r.json()["path"] == "/internal/orders/7?q=1"

    # Without filters the plugin sees the request as received.
    del config["spec"]["routes"][0]["filters"]
    gw.write_config(config)
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2, body
    plain = httpx.get(f"{gw.url}/api/orders/7?q=1", headers={**HOST, "api-version": "1"})
    seen = {k: v for k, v in upstream_headers(plain)}
    assert (seen["x-seen-path"], seen["x-seen-version"]) == ("/api/orders/7", "1")


@pytest.mark.parametrize(
    "script",
    [
        "return { before_upstream = function() error('boom') end }",
        "return { before_upstream = function() while true do end end }",
        set_header("host", "evil.example"),
        set_header("x-a", "1\\r\\nx-evil: 1"),
        "return { before_upstream = function() return { action = 'reject' } end }",
    ],
    ids=["error", "loop", "protected", "crlf", "bad-action"],
)
def test_failing_plugins_answer_500_and_never_reach_the_upstream(start_gateway, echo, port, tmp_path, script):
    write_bundle(tmp_path / "bundles", "bad", script)
    up = echo()
    gw = start_gateway(with_plugin(make_config(port, [backend("echo", up.address)]), "bundles", "bad"))
    r = httpx.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 500
    assert r.json()["code"] == "plugin_failed"
    entry = gw.access_log()[-1]
    assert entry["error"] == "plugin_failed"
    assert entry["backend_id"] is None
    # Routes without plugins are unaffected.
    assert httpx.get(f"{gw.url}/plain", headers=HOST).status_code == 200


def test_a_saturated_executor_answers_503_and_spares_routes_without_plugins(start_gateway, echo, port, tmp_path):
    write_bundle(tmp_path / "bundles", "slow", SLOW)
    up = echo()
    config = with_plugin(
        make_config(port, [backend("echo", up.address)], limits={"max_in_flight": 256}),
        "bundles",
        "slow",
        executor={"threads": 1, "queue_capacity": 1, "queue_timeout_ms": 1000},
    )
    gw = start_gateway(config)

    def plugin_call(_):
        return httpx.get(f"{gw.url}/api/x", headers=HOST, timeout=30).json()["code"]

    with ThreadPoolExecutor(max_workers=40) as pool:
        busy = pool.map(plugin_call, range(80))
        plain = [httpx.get(f"{gw.url}/plain", headers=HOST, timeout=10).status_code for _ in range(5)]
        codes = list(busy)
    # One worker and one queue slot cannot take 80 near-simultaneous calls.
    assert "plugin_overloaded" in codes, codes
    assert set(codes) <= {"plugin_overloaded", "plugin_failed"}, codes
    assert plain == [200] * 5


def run_serve(config: dict, tmp_path: Path) -> subprocess.CompletedProcess:
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    return subprocess.run(
        [str(gatewayd_bin()), "serve", "--config", str(path), "--output", "json"],
        capture_output=True,
        timeout=20,
    )


def port_is_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


@pytest.mark.parametrize(
    "case, exit_code, code",
    [
        ("missing", 3, "PLUGIN_UNAVAILABLE"),
        ("syntax", 1, "PLUGIN_INVALID"),
        ("symlink", 1, "PLUGIN_INVALID"),
    ],
)
def test_unusable_bundles_stop_serve_before_binding(echo, port, tmp_path, case, exit_code, code):
    root = tmp_path / "bundles"
    root.mkdir()
    if case == "syntax":
        write_bundle(root, "p", "return {")
    elif case == "symlink":
        outside = tmp_path / "outside"
        write_bundle(outside, "p", set_header("x-a", "1"))
        os.symlink(outside / "p", root / "p")
    up = echo()
    result = run_serve(with_plugin(make_config(port, [backend("echo", up.address)]), str(root), "p"), tmp_path)
    assert result.returncode == exit_code, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert error["code"] == code
    assert error["pointer"] == "/spec/plugins/0/bundle"
    assert str(tmp_path) not in error["message"]
    assert b'"event":"starting"' not in result.stderr
    assert port_is_free(port)


def test_policies_run_before_plugins(start_gateway, echo, port, tmp_path, jwks, trust, signing_key):
    """A route that binds a JWT policy and plugins: a refused request never
    runs a plugin, an accepted one does (spec V5 section 2: route, policies,
    plugins, upstream)."""
    root = tmp_path / "bundles"
    write_bundle(root, "tag", set_header("x-plugin-ran", "yes"))
    write_bundle(root, "boom", "return { before_upstream = function() error('boom') end }")
    up = echo()
    config = with_plugin(make_config(port, [backend("echo", up.address)]), str(root), "tag")
    spec = config["spec"]
    spec["policies"] = [jwt_policy(jwks.url)]
    spec["plugins"].append({"id": "boom", "bundle": "boom", "config": {}})
    spec["routes"][0]["policy_ids"] = ["jwt"]
    # The /plain route from `with_plugin` becomes /fail: JWT plus a plugin
    # that would answer 500 if it ever ran.
    spec["routes"][1].update(id="fail", policy_ids=["jwt"], plugin_ids=["boom"])
    spec["routes"][1]["matches"][0]["path"]["value"] = "/fail"
    gw = start_gateway(config, env=trust)
    token = signing_key.token("alice")

    # With a valid token the policy accepts and the plugin header reaches the upstream.
    ok = wait_for(lambda: (resp := get(gw, token, "/api/orders")).status_code == 200 and resp)
    assert ["x-plugin-ran", "yes"] in upstream_headers(ok)

    # Without a token the policy answers 401 before any plugin runs: /fail
    # would otherwise be 500, and the upstream (which would echo the plugin
    # header) is never called.
    for path in ["/api/orders", "/fail"]:
        r = get(gw, None, path)
        assert r.status_code == 401, (path, r.text)
        assert r.json()["code"] == "unauthorized"
    refused = [e for e in gw.access_log(until=lambda lines: sum(e["status"] == 401 for e in lines) >= 2)
               if e["status"] == 401]
    assert len(refused) == 2
    assert all(e["backend_id"] is None and e["error"] == "unauthorized" for e in refused), refused

    # The failing plugin is bound and runs once the policy accepts.
    r = get(gw, token, "/fail")
    assert r.status_code == 500
    assert r.json()["code"] == "plugin_failed"


def lua_pool_resets(gw) -> list[dict]:
    resets = []
    for line in gw.log_path.read_text().splitlines():
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue  # a line still being written
        if event.get("event") == "state_reset" and event.get("kind") == "lua_pool":
            resets.append(event)
    return resets


def test_a_reload_shares_the_lua_executor_until_a_bundle_changes(start_gateway, echo, port, tmp_path):
    """V6b: an unchanged reload keeps the executor (no `lua_pool` reset); a
    changed bundle script starts a new one that runs the new code, and the
    reload reports one `lua_pool` reset."""
    root = tmp_path / "bundles"
    write_bundle(root, "tag", set_header("x-tag", "v1"))
    up = echo()
    config = with_plugin(make_config(port, [backend("echo", up.address)]), str(root), "tag")
    gw = start_gateway(config)

    def tag() -> list[str]:
        r = httpx.get(f"{gw.url}/api/x", headers=HOST)
        assert r.status_code == 200, r.text
        return [v for k, v in upstream_headers(r) if k == "x-tag"]

    assert tag() == ["v1"]

    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2, body
    assert tag() == ["v1"]
    assert lua_pool_resets(gw) == [], "an unchanged reload shares the executor"
    # The janitor drops generation 1, which shared the executor (and prunes
    # series): generation 2 keeps a working executor.
    wait_for_event(gw, "generation_drained", generation=1)
    assert tag() == ["v1"]

    write_bundle(root, "tag", set_header("x-tag", "v2"))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 3, body
    assert tag() == ["v2"], "the new generation runs the new bundle code"
    resets = lua_pool_resets(gw)
    assert [r["id"] for r in resets] == ["lua_executor"], resets
    # Dropping generation 2, the last holder of the replaced executor, joins
    # its idle threads at once: nothing is detached, and generation 3 runs.
    wait_for_event(gw, "generation_drained", generation=2)
    assert tag() == ["v2"]
    assert log_events(gw, "lua_worker_detached") == []


def log_events(gw, event: str) -> list[dict]:
    found = []
    for line in gw.log_path.read_text().splitlines():
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue  # a line still being written
        if parsed.get("event") == event:
            found.append(parsed)
    return found


def wait_for_event(gw, event: str, **fields) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        for parsed in log_events(gw, event):
            if all(parsed.get(k) == v for k, v in fields.items()):
                return parsed
        time.sleep(0.1)
    raise AssertionError(f"no {event} {fields} line")
