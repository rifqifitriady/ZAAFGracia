"""Python plugin servers through the real gateway (C4 spec, section 15).

Every scenario starts its own fake plugin server (`plugin_servers.py`) and its
own gateway, and waits on events the fake or the gateway reports instead of
sleeping."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time

import httpx
import pytest

from conftest import backend, gatewayd_bin, make_config
from plugin_servers import FakePlugin

HOST = {"host": "api.localhost"}
SET_TIER = '[{"op": "set", "name": "x-tier", "values": ["gold"]}]'


@pytest.fixture
def fake():
    """Starts fake plugin servers and stops them after the test."""
    started: list[FakePlugin] = []

    def make(**kwargs) -> FakePlugin:
        plugin = FakePlugin(**kwargs)
        started.append(plugin)
        return plugin

    yield make
    for plugin in started:
        plugin.stop()


# ---- configuration helpers ---------------------------------------------------
def server(socket_path: str, **extra) -> dict:
    """Small limits and a quick circuit, so a test does not wait for defaults."""
    return {
        "id": "enrich",
        "socket_path": socket_path,
        "max_in_flight": 8,
        "queue_capacity": 8,
        "queue_timeout_ms": 50,
        "connect_timeout_ms": 500,
        "circuit": {"failure_threshold": 3, "open_ms": 500},
        **extra,
    }


def python_plugin(plugin_id: str, **extra) -> dict:
    return {
        "id": plugin_id,
        "kind": "python",
        "server": "enrich",
        "plugin": "enrich",
        "config": {},
        "input_headers": ["x-user"],
        "owned_headers": ["x-tier"],
        "deadline_ms": 200,
        "failure_mode": "closed",
        "allow_reject": False,
        **extra,
    }


def with_python(config: dict, socket_path: str, plugins: list[dict] | None = None, **server_extra) -> dict:
    """Binds the plugins to the config's `api` route and adds `/plain`, a
    second route without plugins."""
    spec = config["spec"]
    spec["plugin_servers"] = [server(socket_path, **server_extra)]
    spec["plugins"] = plugins or [python_plugin("p")]
    spec["routes"][0]["plugin_ids"] = [p["id"] for p in spec["plugins"]]
    plain = json.loads(json.dumps(spec["routes"][0]))
    plain.update(id="plain", plugin_ids=[])
    plain["matches"][0]["path"]["value"] = "/plain"
    spec["routes"].append(plain)
    return config


def serve(start_gateway, echo, port, plugin: FakePlugin, plugins=None, route_total_timeout_ms=None, **server_extra):
    """A gateway in front of one echo upstream with `plugin` bound to `/api`;
    returns (gateway, config) so a test can change the config and reload."""
    config = make_config(port, [backend("echo", echo().address)], route_total_timeout_ms=route_total_timeout_ms)
    with_python(config, plugin.socket, plugins, **server_extra)
    return start_gateway(config), config


def get(gw, path: str = "/api/x", **headers) -> httpx.Response:
    return httpx.get(f"{gw.url}{path}", headers={**HOST, **headers}, timeout=10)


def raw(gw, method: str, path: str = "/api/x") -> tuple[int, dict[str, str], bytes]:
    """One request on a fresh connection, read to the end of the connection:
    the status, the lowercased headers and every byte after the head."""
    request = f"{method} {path} HTTP/1.1\r\nhost: api.localhost\r\nconnection: close\r\n\r\n"
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as sock:
        sock.sendall(request.encode())
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines[1:])}
    return int(lines[0].split(" ")[1]), headers, body


def upstream_values(response: httpx.Response, name: str) -> list[str]:
    return [v for k, v in response.json()["headers"] if k == name]


def metric(gw, name: str, **labels) -> float | None:
    """The value of `gatewayd_<name>{labels}`, or None when there is no such series."""
    wanted = ",".join(f'{k}="{v}"' for k, v in labels.items())
    prefix = f"gatewayd_{name}{{{wanted}}} " if wanted else f"gatewayd_{name} "
    for line in gw.metrics().splitlines():
        if line.startswith(prefix):
            return float(line.rsplit(" ", 1)[1])
    return None


def until(predicate, timeout: float = 15.0, interval: float = 0.1):
    """Polls `predicate` until it returns something truthy and returns that."""
    end = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= end:
            assert value, f"condition not met within {timeout}s"
            return value
        time.sleep(interval)


def reload_ok(gw, generation: int) -> None:
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == generation, body


def last_access(gw, predicate=lambda e: True) -> dict:
    entries = gw.access_log(until=lambda lines: any(predicate(e) for e in lines))
    matching = [e for e in entries if predicate(e)]
    assert matching, f"no access-log entry matched; saw {entries}"
    return matching[-1]


# ---- 1. mutation and owned headers ---------------------------------------------
def test_a_plugin_sets_its_owned_header_and_a_spoofed_value_never_reaches_the_upstream(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, _ = serve(start_gateway, echo, port, plugin)

    r = get(gw, **{"x-tier": "admin", "x-user": "u1", "authorization": "Bearer t"})
    assert r.status_code == 200
    assert upstream_values(r, "x-tier") == ["gold"]
    # Credentials never go to the plugin but still reach the upstream.
    assert ["authorization", "Bearer t"] in r.json()["headers"]
    seen = plugin.wait_event("execute")
    assert seen["headers"] == {"x-user": ["u1"]}
    assert (seen["route_id"], seen["plugin_id"], seen["path"], seen["method"]) == ("api", "enrich", "/api/x", "GET")
    # The call carries its deadline both ways: the budget in the request and
    # the gRPC timeout (budget plus a few ms) on the wire.
    assert 0 < seen["remaining_timeout_ms"] <= 200, seen
    assert 0 < seen["time_remaining_ms"] <= 210, seen

    # A plugin that answers with no mutation still leaves the client's value out.
    plugin.command("mutate []")
    assert upstream_values(get(gw, **{"x-tier": "admin"}), "x-tier") == []

    # A route without the plugin is untouched: the header is not owned there.
    assert upstream_values(get(gw, "/plain", **{"x-tier": "free"}), "x-tier") == ["free"]
    entry = last_access(gw, lambda e: e.get("route_id") == "api" and e.get("plugin") == "applied")
    assert entry["status"] == 200


def test_a_route_filter_value_survives_and_the_plugin_may_override_it(start_gateway, echo, port, fake):
    """O7: the client's value is removed before the route filters run, so the
    administrator's filter value is what the upstream sees unless the plugin
    sets the header."""
    plugin = fake()
    plugin.command("mutate []")
    gw, config = serve(start_gateway, echo, port, plugin)
    config["spec"]["routes"][0]["filters"] = [
        {"type": "request_header_modifier", "set": [{"name": "x-tier", "value": "filter"}], "remove": []}
    ]
    gw.write_config(config)
    reload_ok(gw, 2)

    assert upstream_values(get(gw, **{"x-tier": "admin"}), "x-tier") == ["filter"]
    plugin.command(f"mutate {SET_TIER}")
    assert upstream_values(get(gw, **{"x-tier": "admin"}), "x-tier") == ["gold"]


def test_the_route_time_left_caps_the_deadline_the_plugin_is_told(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", deadline_ms=1000)], route_total_timeout_ms=300)
    assert get(gw).status_code == 200
    told = plugin.wait_event("execute")["remaining_timeout_ms"]
    assert 0 < told <= 300, told


# ---- 2. fail-closed timeout ----------------------------------------------------
def test_a_fail_closed_timeout_answers_503_within_the_bound(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command("mode slow 1500")
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", deadline_ms=50)])

    started = time.monotonic()
    r = get(gw, **{"x-user": "u1"})
    elapsed = time.monotonic() - started
    assert r.status_code == 503 and r.json()["code"] == "plugin_timeout", r.text
    assert elapsed < 1.0, elapsed
    entry = last_access(gw, lambda e: e.get("plugin") == "failed")
    assert entry["error"] == "plugin_timeout" and entry["backend_id"] is None
    assert (entry["plugin_id"], entry["plugin_error"]) == ("p", "timeout")
    assert entry["stage_ms"]["plugin"] >= 40
    assert metric(gw, "plugin_failures_total", route="api", code="plugin_timeout") == 1
    # The gateway cancelled the call: the server sees the cancellation.
    plugin.wait_event("cancelled", 5)
    # Routes without the plugin stay fast.
    assert get(gw, "/plain").status_code == 200


# ---- 3. fail-open bypass -------------------------------------------------------
def test_a_fail_open_plugin_is_bypassed_and_the_request_goes_on(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command("mode slow 1500")
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", failure_mode="open", deadline_ms=50)])

    started = time.monotonic()
    r = get(gw, **{"x-tier": "admin"})
    assert r.status_code == 200 and time.monotonic() - started < 1.0
    # The owned header is gone from the upstream request even though the plugin did not answer.
    assert upstream_values(r, "x-tier") == []
    entry = last_access(gw, lambda e: e.get("plugin") == "bypassed")
    assert (entry["plugin_id"], entry["plugin_error"], entry["error"]) == ("p", "timeout", None)
    assert entry["status"] == 200 and entry["backend_id"] == "echo"
    assert metric(gw, "plugin_bypassed_total", route="api", code="plugin_timeout") == 1
    assert metric(gw, "plugin_failures_total", route="api", code="plugin_timeout") is None


# ---- 4. overload ---------------------------------------------------------------
def test_an_overloaded_server_answers_503_at_once_and_spares_other_routes(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command("mode slow 700")
    gw, _ = serve(
        start_gateway, echo, port, plugin, [python_plugin("p", deadline_ms=1000)], max_in_flight=1, queue_capacity=0
    )
    first: dict = {}
    thread = threading.Thread(target=lambda: first.setdefault("r", get(gw)))
    thread.start()
    try:
        plugin.wait_event("execute", 5)  # the only permit is now held
        r = get(gw)
        assert r.status_code == 503 and r.json()["code"] == "plugin_overloaded", r.text
        # The refusal did not wait for the held call, which is still running.
        assert thread.is_alive()
        assert get(gw, "/plain").status_code == 200
    finally:
        thread.join()
    assert first["r"].status_code == 200
    entry = last_access(gw, lambda e: e.get("plugin_error") == "overloaded")
    assert (entry["plugin"], entry["error"], entry["plugin_id"]) == ("overloaded", "plugin_overloaded", "p")
    # An overloaded answer says nothing about the server's health.
    assert metric(gw, "plugin_circuit_state", server="enrich") == 0


# ---- 5. malformed outputs ------------------------------------------------------
CANARY = "canary-value-9f3a"


@pytest.mark.parametrize(
    "command, error",
    [
        ('mutate [{"op": "set", "name": "host", "values": ["evil.example"]}]', "protected_header"),
        (f'mutate [{{"op": "set", "name": "x-other", "values": ["{CANARY}"]}}]', "not_owned"),
        ("mode empty", "empty_response"),
        ("mode garbage", "grpc_internal"),
        ("mode oversize 4000", "grpc_other"),
        ("mode status INTERNAL", "grpc_internal"),
    ],
    ids=["protected", "not-owned", "empty", "garbage", "oversize", "internal"],
)
def test_malformed_outputs_fail_closed_and_leak_nothing(start_gateway, echo, port, fake, command, error):
    plugin = fake()
    plugin.command(command)
    gw, _ = serve(start_gateway, echo, port, plugin, max_response_bytes=1024)

    r = get(gw, **{"x-user": "u1"})
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed", r.text
    assert CANARY not in r.text and "x-other" not in r.text and "evil.example" not in r.text
    entry = last_access(gw, lambda e: e.get("plugin") == "failed")
    assert (entry["plugin_error"], entry["backend_id"]) == (error, None)
    # Neither the log nor the metrics carry a header name or value from the plugin.
    text = gw.log_path.read_text() + gw.metrics()
    assert CANARY not in text and "evil.example" not in text
    assert get(gw, "/plain").status_code == 200


def test_a_malformed_output_fails_open_without_leaking_or_applying_anything(start_gateway, echo, port, fake):
    """The mutation list is refused as a whole: the valid first mutation is not applied."""
    plugin = fake()
    plugin.command(
        f'mutate [{{"op": "set", "name": "x-tier", "values": ["gold"]}}, '
        f'{{"op": "set", "name": "x-other", "values": ["{CANARY}"]}}]'
    )
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", failure_mode="open")])

    r = get(gw, **{"x-tier": "admin"})
    assert r.status_code == 200
    assert upstream_values(r, "x-tier") == [] and upstream_values(r, "x-other") == []
    entry = last_access(gw, lambda e: e.get("plugin") == "bypassed")
    assert (entry["plugin_error"], entry["error"]) == ("not_owned", None)
    assert CANARY not in gw.log_path.read_text() + gw.metrics()


# ---- 6. crash and recovery -----------------------------------------------------
def test_a_crashed_server_opens_the_circuit_and_it_closes_after_a_restart(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, _ = serve(start_gateway, echo, port, plugin)
    assert get(gw).status_code == 200

    plugin.kill()
    codes = [get(gw) for _ in range(6)]
    assert {r.status_code for r in codes} == {503}
    assert {r.json()["code"] for r in codes} == {"plugin_unavailable"}
    until(lambda: metric(gw, "plugin_circuit_state", server="enrich") == 2)
    assert metric(gw, "plugin_server_up", server="enrich") == 0
    # With the circuit open a request fails at once, without a connection attempt.
    started = time.monotonic()
    assert get(gw).status_code == 503
    assert time.monotonic() - started < 0.5
    assert get(gw, "/plain").status_code == 200
    assert metric(gw, "plugin_circuit_opens_total", server="enrich") >= 1

    plugin.restart()
    plugin.command(f"mutate {SET_TIER}")
    until(lambda: get(gw).status_code == 200, 20)
    assert metric(gw, "plugin_circuit_state", server="enrich") == 0
    assert metric(gw, "plugin_server_up", server="enrich") == 1
    assert metric(gw, "plugin_server_reconnects_total", server="enrich") >= 1
    events = [line["event"] for line in gw.lines() if str(line.get("event", "")).startswith("plugin_")]
    assert "plugin_server_disconnected" in events and events.count("plugin_server_connected") >= 2
    assert "plugin_circuit_open" in events and "plugin_circuit_closed" in events


def test_an_open_circuit_bypasses_a_fail_open_plugin_without_calling_it(start_gateway, echo, port, fake):
    plugin = fake()
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", failure_mode="open")])
    plugin.kill()
    for _ in range(4):
        r = get(gw, **{"x-tier": "admin"})
        assert r.status_code == 200 and upstream_values(r, "x-tier") == []
    until(lambda: metric(gw, "plugin_circuit_state", server="enrich") == 2)
    r = get(gw, **{"x-tier": "admin"})
    assert r.status_code == 200 and upstream_values(r, "x-tier") == []
    assert (metric(gw, "plugin_bypassed_total", route="api", code="plugin_unavailable") or 0) >= 4
    entry = last_access(gw, lambda e: e.get("plugin") == "bypassed")
    assert (entry["plugin_error"], entry["error"]) == ("unavailable", None)


def test_failures_that_say_nothing_about_the_server_never_open_the_circuit(start_gateway, echo, port, fake):
    """Only a successful call resets the consecutive count, and the request
    path never feeds its own errors in: failures that are not counted (invalid
    output, an overloaded server) never open the circuit however often they
    come."""
    plugin = fake()
    plugin.command('mutate [{"op": "set", "name": "x-other", "values": ["v"]}]')
    gw, _ = serve(start_gateway, echo, port, plugin)
    for _ in range(8):
        assert get(gw).status_code == 500
    plugin.command("mode exhausted")
    for _ in range(8):
        assert get(gw).status_code == 503
    assert metric(gw, "plugin_circuit_state", server="enrich") == 0
    assert (metric(gw, "plugin_circuit_opens_total", server="enrich") or 0) == 0
    plugin.command("mode ok")
    plugin.command(f"mutate {SET_TIER}")
    assert get(gw).status_code == 200


def test_counted_failures_open_the_circuit_only_when_a_success_does_not_come_between(start_gateway, echo, port, fake):
    plugin = fake()
    gw, _ = serve(start_gateway, echo, port, plugin)  # threshold 3
    for _ in range(4):
        plugin.command("mode status INTERNAL")
        assert get(gw).status_code == 500
        assert get(gw).status_code == 500
        plugin.command("mode ok")
        assert get(gw).status_code == 200  # the success resets the count
    assert metric(gw, "plugin_circuit_state", server="enrich") == 0
    plugin.command("mode status INTERNAL")
    for _ in range(3):
        assert get(gw).status_code == 500
    until(lambda: metric(gw, "plugin_circuit_state", server="enrich") == 2)
    assert metric(gw, "plugin_circuit_opens_total", server="enrich") == 1


# ---- 7. reject -----------------------------------------------------------------
REJECT = {
    "status": 403,
    "body": "denied",
    "headers": [["content-type", "text/plain; charset=utf-8"], ["retry-after", "7"]],
}


def test_a_reject_is_answered_only_when_the_binding_allows_it(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"reject {json.dumps(REJECT)}")
    gw, config = serve(start_gateway, echo, port, plugin, [python_plugin("p", allow_reject=True)])

    r = get(gw)
    assert r.status_code == 403 and r.text == "denied"
    assert r.headers["retry-after"] == "7"
    assert r.headers["content-type"] == "text/plain; charset=utf-8"
    assert r.headers["content-length"] == "6"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "x-request-id" in r.headers
    entry = last_access(gw, lambda e: e.get("plugin") == "rejected")
    assert (entry["error"], entry["status"], entry["backend_id"]) == ("plugin_rejected", 403, None)
    assert entry["plugin_id"] == "p" and "plugin_error" not in entry
    assert entry["request_id"] == r.headers["x-request-id"]
    assert metric(gw, "plugin_rejections_total", route="api") == 1
    assert metric(gw, "plugin_failures_total", route="api", code="plugin_failed") is None

    # The same plugin answer for a binding without `allow_reject` is a failure.
    config["spec"]["plugins"][0]["allow_reject"] = False
    gw.write_config(config)
    reload_ok(gw, 2)
    r = get(gw)
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed"
    entry = last_access(gw, lambda e: e.get("plugin_error") == "invalid_reject")
    assert entry["plugin"] == "failed"


def test_a_reject_for_a_head_request_has_the_head_and_no_body(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"reject {json.dumps(REJECT)}")
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", allow_reject=True)])

    status, headers, body = raw(gw, "HEAD")
    assert status == 403
    assert body == b"", body
    # The head says what a GET would carry: the length of the body that is not sent.
    assert headers["content-length"] == "6"
    assert headers["retry-after"] == "7"
    assert headers["content-type"] == "text/plain; charset=utf-8"
    entry = last_access(gw, lambda e: e.get("method") == "HEAD" and e.get("plugin") == "rejected")
    assert (entry["error"], entry["status"]) == ("plugin_rejected", 403)
    # The same reject for GET carries the body on the wire.
    status, headers, body = raw(gw, "GET")
    assert (status, body) == (403, b"denied")


def test_a_reject_with_an_empty_body_writes_no_body_and_adds_no_content_type(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command('reject {"status": 429, "body": "", "headers": [["retry-after", "3"]]}')
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", allow_reject=True)])

    status, headers, body = raw(gw, "GET")
    assert status == 429 and body == b""
    assert headers["content-length"] == "0"
    assert headers["retry-after"] == "3"
    assert "content-type" not in headers
    assert headers["cache-control"] == "no-store" and "x-request-id" in headers
    entry = last_access(gw, lambda e: e.get("plugin") == "rejected")
    assert (entry["error"], entry["status"]) == ("plugin_rejected", 429)


def test_a_reject_body_without_a_content_type_is_served_as_plain_text(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command('reject {"status": 451, "body": "nope", "headers": []}')
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", allow_reject=True)])
    r = get(gw)
    assert (r.status_code, r.text) == (451, "nope")
    assert r.headers["content-type"] == "text/plain; charset=utf-8"


def test_a_reject_that_breaks_the_limits_is_a_failure(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command('reject {"status": 302, "body": "", "headers": []}')
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", allow_reject=True)])
    r = get(gw)
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed"
    plugin.command('reject {"status": 403, "body": "x", "headers": [["set-cookie", "a=b"]]}')
    r = get(gw)
    assert r.status_code == 500 and "set-cookie" not in r.headers
    entry = last_access(gw, lambda e: e.get("plugin_error") == "invalid_reject")
    assert entry["plugin"] == "failed"


# ---- the bypass count: once per request, under the first bypass ---------------
def test_the_bypass_metric_counts_one_per_request_and_a_later_reject_drops_it(start_gateway, echo, port, fake):
    """The metric counts requests that continued after at least one fail-open
    binding went without its plugin, once per request and under the code of
    the first such binding; a request that a later binding rejects or fails
    is counted under that outcome only (spec 11.2)."""
    first, second = fake(), fake()
    first.command("mode exhausted")
    second.command("mode exhausted")
    config = make_config(port, [backend("echo", echo().address)])
    with_python(
        config,
        first.socket,
        [
            python_plugin("a", failure_mode="open", owned_headers=["x-a"]),
            python_plugin("b", server="second", failure_mode="open", owned_headers=["x-b"]),
        ],
    )
    config["spec"]["plugin_servers"].append(server(second.socket, id="second"))
    gw = start_gateway(config)

    assert get(gw).status_code == 200
    # Two bindings continued without their plugin; one request is counted.
    assert metric(gw, "plugin_bypassed_total", route="api", code="plugin_overloaded") == 1
    entry = last_access(gw, lambda e: e.get("plugin") == "bypassed")
    assert entry["plugin_id"] == "a"

    # A fail-open binding bypassed, then a fail-closed one rejects: the bypass is not counted.
    second.command("mode ok")
    second.command(f"reject {json.dumps(REJECT)}")
    config["spec"]["plugins"][1].update(failure_mode="closed", allow_reject=True)
    gw.write_config(config)
    reload_ok(gw, 2)
    assert get(gw).status_code == 403
    assert metric(gw, "plugin_rejections_total", route="api") == 1
    assert metric(gw, "plugin_bypassed_total", route="api", code="plugin_overloaded") == 1


# ---- 8. reload -----------------------------------------------------------------
def test_a_reload_keeps_an_unchanged_connection_and_applies_a_changed_binding(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, config = serve(start_gateway, echo, port, plugin, [python_plugin("p", config={"value": "blue"})])
    assert get(gw).status_code == 200
    assert plugin.wait_event("execute")["config"] == {"value": "blue"}
    plugin.drain()

    # Nothing changed: no new connection, no new Describe, no state_reset for the server.
    reload_ok(gw, 2)
    assert get(gw).status_code == 200
    seen = plugin.wait_event("execute")
    assert seen["config"] == {"value": "blue"}
    assert not [e for e in plugin.drain() if e["event"] == "describe"]
    resets = [e for e in gw.lines() if e.get("event") == "state_reset" and e.get("kind") == "plugin_server"]
    assert resets == []

    # Only the plugin config changes: it applies to the next request.
    config["spec"]["plugins"][0]["config"] = {"value": "green"}
    gw.write_config(config)
    reload_ok(gw, 3)
    assert get(gw).status_code == 200
    assert plugin.wait_event("execute")["config"] == {"value": "green"}
    resets = [e for e in gw.lines() if e.get("event") == "state_reset" and e.get("kind") == "plugin_server"]
    assert resets == []

    # A changed server definition gets a new client, reported once.
    config["spec"]["plugin_servers"][0]["max_in_flight"] = 4
    gw.write_config(config)
    reload_ok(gw, 4)
    assert get(gw).status_code == 200
    resets = [e for e in gw.lines() if e.get("event") == "state_reset" and e.get("kind") == "plugin_server"]
    assert [e["id"] for e in resets] == ["enrich"], resets


def test_a_reload_keeps_the_circuit_of_an_unchanged_server(start_gateway, echo, port, fake):
    plugin = fake()
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p")], circuit={"failure_threshold": 2, "open_ms": 60000})
    plugin.command("mode status INTERNAL")
    assert get(gw).status_code == 500 and get(gw).status_code == 500
    until(lambda: metric(gw, "plugin_circuit_state", server="enrich") == 2)
    reload_ok(gw, 2)
    # The circuit is still open after the reload: the call fails without reaching the server.
    plugin.drain()
    r = get(gw)
    assert r.status_code == 503 and r.json()["code"] == "plugin_unavailable"
    assert metric(gw, "plugin_circuit_state", server="enrich") == 2
    assert not [e for e in plugin.drain() if e["event"] == "execute"]


def test_a_reload_naming_a_missing_plugin_is_refused_and_the_old_generation_serves(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, config = serve(start_gateway, echo, port, plugin)
    config["spec"]["plugins"][0]["plugin"] = "absent"
    gw.write_config(config)
    status, problem = gw.admin("POST", "/v1/reload")
    assert status == 422, problem
    error = problem["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_INVALID", "/spec/plugins/0/plugin")
    assert upstream_values(get(gw), "x-tier") == ["gold"]
    status, body = gw.admin("GET", "/v1/status")
    assert body["generation"] == 1


def test_a_reload_with_the_server_down_succeeds_when_nothing_about_it_changed(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, _ = serve(start_gateway, echo, port, plugin)
    assert get(gw).status_code == 200
    plugin.kill()
    reload_ok(gw, 2)
    plugin.restart()
    plugin.command(f"mutate {SET_TIER}")
    until(lambda: get(gw).status_code == 200, 20)


def test_a_server_that_is_down_at_start_refuses_a_fail_closed_config_and_only_warns_for_fail_open(
    start_gateway, echo, port, fake, tmp_path
):
    plugin = fake()
    socket_path = plugin.socket
    plugin.stop()
    closed = with_python(make_config(port, [backend("echo", echo().address)]), socket_path)
    result = run_serve(closed, tmp_path)
    assert result.returncode == 3, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")
    assert socket_path not in error["message"]

    opened = with_python(
        make_config(port, [backend("echo", echo().address)]), socket_path, [python_plugin("p", failure_mode="open")]
    )
    gw = start_gateway(opened)
    assert get(gw, **{"x-tier": "admin"}).status_code == 200
    assert any(e.get("event") == "plugin_server_unverified" for e in gw.lines())


# ---- 9. check and explain ------------------------------------------------------
def gatewayd(*args: str, timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run([str(gatewayd_bin()), *args], capture_output=True, text=True, timeout=timeout)


def run_serve(config: dict, tmp_path) -> subprocess.CompletedProcess:
    path = tmp_path / "serve.json"
    path.write_text(json.dumps(config))
    return gatewayd("serve", "--config", str(path), "--output", "json")


def write_config(config: dict, tmp_path):
    path = tmp_path / "check.json"
    path.write_text(json.dumps(config))
    return path


def test_check_and_explain_are_static(echo, port, tmp_path):
    """The server path does not exist: a command that opened it would fail."""
    config = with_python(make_config(port, [backend("echo", echo().address)]), "/tmp/zaaf-py-no-such-dir/enrich.sock")
    path = write_config(config, tmp_path)

    out = gatewayd("check", "--config", str(path), "--output", "json")
    body = json.loads(out.stdout)
    assert out.returncode == 0, out.stdout
    assert body["validation_scope"] == "static"
    assert (body["counts"]["plugin_servers"], body["counts"]["python_plugins"]) == (1, 1)
    out = gatewayd(
        "explain", "--config", str(path), "--host", "api.localhost", "--method", "GET", "--path", "/api/x", "--output", "json"
    )
    assert out.returncode == 0, out.stderr
    assert '"p"' in out.stdout


def test_check_can_probe_the_servers(echo, port, fake, tmp_path):
    plugin = fake()
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket)
    path = write_config(config, tmp_path)

    out = gatewayd("check", "--config", str(path), "--probe-plugins", "--output", "json")
    body = json.loads(out.stdout)
    assert out.returncode == 0, out.stdout
    assert (body["validation_scope"], body["plugin_servers_probed"]) == ("static+plugin_servers", 1)
    plugin.wait_event("describe", 5)

    plugin.stop()
    out = gatewayd("check", "--config", str(path), "--probe-plugins", "--output", "json")
    assert out.returncode == 3, out.stdout
    assert json.loads(out.stdout)["errors"][0]["code"] == "PLUGIN_UNAVAILABLE"
    # Without the flag the same file is still valid.
    assert gatewayd("check", "--config", str(path), "--output", "json").returncode == 0


def test_check_probes_a_missing_plugin_as_invalid(echo, port, fake, tmp_path):
    plugin = fake(plugins=("other",))
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket)
    path = write_config(config, tmp_path)
    out = gatewayd("check", "--config", str(path), "--probe-plugins", "--output", "json")
    assert out.returncode != 0, out.stdout
    error = json.loads(out.stdout)["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_INVALID", "/spec/plugins/0/plugin")


# ---- 10. socket permissions ----------------------------------------------------
def test_a_world_accessible_socket_is_refused_before_anything_is_sent(echo, port, fake, tmp_path):
    plugin = fake(chmod="666")
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket)
    result = run_serve(config, tmp_path)
    assert result.returncode == 3, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")
    assert plugin.socket not in error["message"]
    assert '"event":"starting"' not in result.stderr
    assert not [e for e in plugin.drain() if e["event"] in ("describe", "execute")]


def test_a_symlinked_socket_path_is_refused(echo, port, fake, tmp_path):
    plugin = fake()
    links = tempfile.mkdtemp(prefix="zaaf-ln-", dir="/tmp")
    try:
        link = os.path.join(links, "enrich.sock")
        os.symlink(plugin.socket, link)
        config = with_python(make_config(port, [backend("echo", echo().address)]), link)
        result = run_serve(config, tmp_path)
        assert result.returncode == 3, result.stderr
        assert json.loads(result.stdout)["errors"][0]["code"] == "PLUGIN_UNAVAILABLE"
        assert not [e for e in plugin.drain() if e["event"] in ("describe", "execute")]
    finally:
        shutil.rmtree(links, ignore_errors=True)


# ---- 11. status and metrics ----------------------------------------------------
def test_status_and_metrics_describe_the_server_without_its_path(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, _ = serve(start_gateway, echo, port, plugin)
    assert get(gw).status_code == 200

    status, body = gw.admin("GET", "/v1/status")
    assert status == 200 and "python_plugins" in body["capabilities"]
    [row] = body["python_plugins"]
    assert (row["id"], row["state"], row["circuit"]) == ("enrich", "connected", "closed")
    assert row["in_flight"] == 0 and row["queue_depth"] == 0 and row["last_error_code"] is None
    assert row["connected_at_ms"] > 0
    assert plugin.socket not in json.dumps(body)

    assert metric(gw, "plugin_server_up", server="enrich") == 1
    assert metric(gw, "plugin_circuit_state", server="enrich") == 0
    assert metric(gw, "plugin_server_in_flight", server="enrich") == 0
    text = gw.metrics()
    assert re.search(r'gatewayd_plugin_call_seconds_count\{plugin="p"\} 1', text), text
    assert plugin.socket not in text

    plugin.kill()
    until(lambda: gw.admin("GET", "/v1/status")[1]["python_plugins"][0]["state"] == "connecting")
    assert gw.admin("GET", "/v1/status")[1]["python_plugins"][0]["last_error_code"] == "unreachable"
