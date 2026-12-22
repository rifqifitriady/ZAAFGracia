"""The C4b end-to-end scenarios again, with the real plugin server instead of the fake (C4 spec section 15).

The gateway is the real `gatewayd`; the plugin server is `python/plugin-server` in a subprocess
(`real_plugin_server.RealPlugin`). The scripted behaviour comes from the test-only `chaos` plugin, steered by a
control file, and the reference plugins `add-header` and `tier` are used as shipped. Helpers are the ones
test_python_plugin.py defines for the fake. Items that need Linux and root are skipped elsewhere, or fail when
ZAAF_REQUIRE_LINUX_BOUNDARY=1 (CI sets it on its Linux root step).
"""

from __future__ import annotations

import json
import os
import stat
import threading
import time

import pytest

from conftest import backend, make_config
from real_plugin_server import RealPlugin, linux_root
from test_python_plugin import (
    CANARY,
    REJECT,
    get,
    gatewayd,
    last_access,
    metric,
    python_plugin,
    reload_ok,
    run_serve,
    serve,
    until,
    upstream_values,
    with_python,
    write_config,
)

SET_TIER = [{"op": "set", "name": "x-tier", "values": ["gold"]}]


@pytest.fixture
def real():
    """Starts real plugin servers and stops them after the test."""
    started: list[RealPlugin] = []

    def make(**kwargs) -> RealPlugin:
        plugin = RealPlugin(**kwargs)
        started.append(plugin)
        return plugin

    yield make
    for plugin in started:
        plugin.stop()


def chaos(plugin: RealPlugin, plugin_id: str = "p", **extra) -> dict:
    """A binding of the scripted test plugin."""
    return python_plugin(plugin_id, plugin="chaos", config=plugin.binding_config, **extra)


# ---- 1. mutation, owned headers and the shipped plugins ------------------------
def test_a_real_plugin_sets_its_owned_header_and_a_spoofed_value_never_reaches_the_upstream(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="ok", mutations=SET_TIER)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])

    r = get(gw, **{"x-tier": "admin", "x-user": "u1", "authorization": "Bearer t"})
    assert r.status_code == 200
    assert upstream_values(r, "x-tier") == ["gold"]
    assert ["authorization", "Bearer t"] in r.json()["headers"]  # reaches the upstream, never the plugin
    seen = plugin.wait_event("execute")
    assert seen["headers"] == {"x-user": ["u1"]}
    assert (seen["route_id"], seen["path"], seen["method"]) == ("api", "/api/x", "GET")

    plugin.control(mode="ok", mutations=[])
    assert upstream_values(get(gw, **{"x-tier": "admin"}), "x-tier") == []
    assert upstream_values(get(gw, "/plain", **{"x-tier": "free"}), "x-tier") == ["free"]


def test_the_shipped_plugins_work_through_the_gateway(start_gateway, echo, port, real):
    plugin = real()
    plugins = [
        python_plugin("gw", plugin="add-header", config={"value": "gateway-mvp"}, input_headers=[], owned_headers=["x-gateway"]),
        python_plugin(
            "tier",
            plugin="tier",
            config={"default_tier": "free", "tiers": {"k1": "gold"}},
            input_headers=["x-api-key-id"],
            owned_headers=["x-tier"],
            failure_mode="open",
        ),
    ]
    gw, _ = serve(start_gateway, echo, port, plugin, plugins)

    r = get(gw, **{"x-api-key-id": "k1", "x-gateway": "spoof", "x-tier": "admin"})
    assert r.status_code == 200
    assert upstream_values(r, "x-gateway") == ["gateway-mvp"]
    assert upstream_values(r, "x-tier") == ["gold"]
    assert upstream_values(get(gw, **{"x-api-key-id": "other"}), "x-tier") == ["free"]
    assert upstream_values(get(gw), "x-tier") == ["free"]


def test_a_config_the_plugins_schema_refuses_stops_the_start(echo, port, real, tmp_path):
    plugin = real()
    plugins = [python_plugin("gw", plugin="add-header", config={}, input_headers=[], owned_headers=["x-gateway"])]
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket, plugins)
    result = run_serve(config, tmp_path)
    assert result.returncode == 1, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert error["code"] == "PLUGIN_INVALID" and error["pointer"].startswith("/spec/plugins/0/config")


# ---- 2. deadline and cancellation ----------------------------------------------
def test_a_slow_real_handler_times_out_and_is_cancelled_on_the_server(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="slow", ms=3000)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin, deadline_ms=50)])

    started = time.monotonic()
    r = get(gw, **{"x-user": "u1"})
    assert r.status_code == 503 and r.json()["code"] == "plugin_timeout", r.text
    assert time.monotonic() - started < 2.0  # far under the handler's 3 s, far over the 50 ms deadline
    entry = last_access(gw, lambda e: e.get("plugin") == "failed")
    assert (entry["plugin_id"], entry["plugin_error"]) == ("p", "timeout")
    plugin.wait_event("cancelled", 5)  # the gateway's RST_STREAM reached the handler
    assert get(gw, "/plain").status_code == 200


def test_a_handler_that_blocks_the_event_loop_still_times_out_at_the_gateway(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="block", ms=1500)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin, deadline_ms=100)])
    started = time.monotonic()
    r = get(gw)
    assert r.status_code == 503 and r.json()["code"] == "plugin_timeout", r.text
    assert time.monotonic() - started < 1.0  # the gateway did not wait for the blocked loop (1.5 s)
    assert get(gw, "/plain").status_code == 200
    plugin.control(mode="ok", mutations=SET_TIER)
    until(lambda: get(gw).status_code == 200, 15)  # the server is healthy again once the loop is free


def test_a_fail_open_binding_is_bypassed_and_the_owned_header_is_stripped(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="slow", ms=600)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin, failure_mode="open", deadline_ms=50)])
    r = get(gw, **{"x-tier": "admin"})
    assert r.status_code == 200 and upstream_values(r, "x-tier") == []
    entry = last_access(gw, lambda e: e.get("plugin") == "bypassed")
    assert (entry["plugin_id"], entry["plugin_error"]) == ("p", "timeout")


# ---- 3. the server's own limits and errors -------------------------------------
def test_the_servers_concurrency_limit_is_plugin_overloaded_and_does_not_open_the_circuit(start_gateway, echo, port, real):
    plugin = real(max_in_flight=1)  # the server admits one call; the gateway's own limits are 8 and 8
    plugin.control(mode="slow", ms=900)  # the held call; the binding deadline is capped at 1000 ms
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin, deadline_ms=1000)])
    first: dict = {}
    thread = threading.Thread(target=lambda: first.setdefault("r", get(gw)))
    thread.start()
    try:
        plugin.wait_event("execute", 5)
        r = get(gw)
        assert r.status_code == 503 and r.json()["code"] == "plugin_overloaded", r.text
        assert thread.is_alive()  # the refusal did not wait for the held call
        assert get(gw, "/plain").status_code == 200
    finally:
        thread.join()
    assert first["r"].status_code == 200
    entry = last_access(gw, lambda e: e.get("plugin_error") == "overloaded")
    assert (entry["plugin"], entry["error"], entry["plugin_id"]) == ("overloaded", "plugin_overloaded", "p")
    assert metric(gw, "plugin_circuit_state", server="enrich") == 0


def test_a_handler_exception_is_a_500_that_leaks_nothing(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="raise")
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    r = get(gw)
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed", r.text
    entry = last_access(gw, lambda e: e.get("plugin") == "failed")
    assert (entry["plugin_error"], entry["backend_id"]) == ("grpc_internal", None)
    assert "canary-in-exception" not in r.text + gw.log_path.read_text() + gw.metrics()
    assert "handler_error plugin=chaos error=RuntimeError" in plugin.log()  # the author sees it in the journal


@pytest.mark.parametrize(
    "mutations, error",
    [
        ([{"op": "set", "name": "host", "values": ["evil.example"]}], "protected_header"),
        ([{"op": "set", "name": "x-other", "values": [CANARY]}], "not_owned"),
    ],
    ids=["protected", "not-owned"],
)
def test_an_answer_the_gateway_refuses_fails_closed_and_leaks_nothing(start_gateway, echo, port, real, mutations, error):
    plugin = real()
    plugin.control(mode="ok", mutations=mutations)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    r = get(gw)
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed", r.text
    assert CANARY not in r.text + gw.log_path.read_text() + gw.metrics() and "evil.example" not in r.text
    entry = last_access(gw, lambda e: e.get("plugin") == "failed")
    assert (entry["plugin_error"], entry["backend_id"]) == (error, None)  # the upstream was never called


def test_a_reject_is_answered_only_when_the_binding_allows_it(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="ok", reject=REJECT)
    gw, config = serve(start_gateway, echo, port, plugin, [chaos(plugin, allow_reject=True)])
    r = get(gw)
    assert r.status_code == 403 and r.text == "denied" and r.headers["retry-after"] == "7"
    config["spec"]["plugins"][0]["allow_reject"] = False
    gw.write_config(config)
    reload_ok(gw, 2)
    r = get(gw)
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed"
    assert last_access(gw, lambda e: e.get("plugin_error") == "invalid_reject")["plugin"] == "failed"


# ---- 4. crash and recovery -----------------------------------------------------
def test_a_killed_real_server_opens_the_circuit_and_it_closes_after_a_restart(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="ok", mutations=SET_TIER)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    assert get(gw).status_code == 200

    plugin.kill()
    codes = [get(gw) for _ in range(6)]
    assert {r.status_code for r in codes} == {503} and {r.json()["code"] for r in codes} == {"plugin_unavailable"}
    until(lambda: metric(gw, "plugin_circuit_state", server="enrich") == 2)
    started = time.monotonic()
    assert get(gw).status_code == 503 and time.monotonic() - started < 0.5
    assert get(gw, "/plain").status_code == 200

    plugin.restart()  # a new process; the server removes the stale socket itself
    until(lambda: get(gw).status_code == 200, 20)
    assert metric(gw, "plugin_circuit_state", server="enrich") == 0
    assert metric(gw, "plugin_server_up", server="enrich") == 1


def test_a_server_killed_during_a_call_fails_that_call_as_unavailable(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="exit")  # the handler ends the whole process
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin, deadline_ms=1000)])
    r = get(gw)
    assert r.status_code == 503 and r.json()["code"] == "plugin_unavailable", r.text
    plugin.control(mode="ok", mutations=SET_TIER)
    plugin.restart()
    until(lambda: get(gw).status_code == 200, 20)


# ---- 5. reload, check and the handshake -----------------------------------------
def test_a_reload_naming_a_plugin_the_real_server_does_not_have_is_refused(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="ok", mutations=SET_TIER)
    gw, config = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    config["spec"]["plugins"][0]["plugin"] = "absent"
    gw.write_config(config)
    status, problem = gw.admin("POST", "/v1/reload")
    assert status == 422, problem
    error = problem["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_INVALID", "/spec/plugins/0/plugin")
    assert upstream_values(get(gw), "x-tier") == ["gold"]


def test_a_reload_with_the_real_server_down_succeeds_when_nothing_about_it_changed(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="ok", mutations=SET_TIER)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    assert get(gw).status_code == 200
    plugin.kill()
    reload_ok(gw, 2)
    plugin.restart()
    until(lambda: get(gw).status_code == 200, 20)


def test_check_probes_the_real_server(echo, port, real, tmp_path):
    plugin = real()
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket, [chaos(plugin)])
    path = write_config(config, tmp_path)
    out = gatewayd("check", "--config", str(path), "--probe-plugins", "--output", "json")
    body = json.loads(out.stdout)
    assert out.returncode == 0, out.stdout
    assert (body["validation_scope"], body["plugin_servers_probed"]) == ("static+plugin_servers", 1)


# ---- 6. socket permissions (spec section 15, item 10) ----------------------------
def test_the_real_servers_socket_is_private_and_the_gateway_accepts_it(start_gateway, echo, port, real):
    plugin = real()
    info = os.lstat(plugin.socket)
    assert stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o660
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    [row] = gw.admin("GET", "/v1/status")[1]["python_plugins"]
    assert (row["state"], row["circuit"]) == ("connected", "closed")


@pytest.mark.skipif(not linux_root(), reason="needs Linux and root (CI runs it with sudo and ZAAF_REQUIRE_LINUX_BOUNDARY=1)")
def test_a_socket_owned_by_another_user_is_refused(echo, port, real, tmp_path):
    plugin = real()
    os.chown(plugin.socket, 65534, 65534)  # the file now has another owner than the process behind it
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket, [chaos(plugin)])
    result = run_serve(config, tmp_path)
    assert result.returncode == 3, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")
    assert plugin.socket not in error["message"]


def test_the_linux_root_tests_are_not_silently_skipped_in_ci():
    if os.environ.get("ZAAF_REQUIRE_LINUX_BOUNDARY") == "1":
        assert linux_root(), "ZAAF_REQUIRE_LINUX_BOUNDARY=1 but this run is not Linux root"
