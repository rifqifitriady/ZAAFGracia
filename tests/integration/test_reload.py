"""100 reloads at about 100 requests per second without errors (V6a, NFR-04)."""

from __future__ import annotations

import json
import threading
import time

import httpx

from conftest import REPO, backend, make_config
from jwks_server import JwksServer

# Fixtures and helpers of the V4 policy tests and the V5 Lua tests (pytest
# finds a fixture imported into the module).
from test_lua import upstream_headers, with_plugin  # noqa: F401
from test_policy import (  # noqa: F401
    get, jwks, jwt_policy, limit_policy, policy_config, signing_key, trust,
)

HOST = {"host": "api.localhost"}
WORKERS = 4
PER_WORKER_RATE = 25  # requests per second per worker: about 100 req/s in all
RELOADS = 100
# A reload takes a few milliseconds, so without pacing all 100 would finish
# before the load generator sent more than a handful of requests. One reload
# every 100 ms spreads them over about 10 s, i.e. about 1000 requests.
RELOAD_INTERVAL = 0.1


def config_for(port: int, generation: int, blue: str, green: str) -> dict:
    """Odd generations route to `blue` (echo-a), even ones to `green` (echo-b).
    The route id follows the colour too, so a log line whose `generation`,
    `route_id` and `backend_id` disagree shows a request that was served by
    one generation but logged or routed by another."""
    if generation % 2:
        config = make_config(port, [backend("blue", blue)])
        config["spec"]["routes"][0]["id"] = "route-blue"
    else:
        config = make_config(port, [backend("green", green)])
        config["spec"]["routes"][0]["id"] = "route-green"
    return config


def test_100_reloads_under_load_lose_no_request(start_gateway, echo, port):
    a, b = echo("echo-a", quiet=True), echo("echo-b", quiet=True)
    gw = start_gateway(config_for(port, 1, a.address, b.address))
    responses: list[tuple[int, str | None, str | None]] = []
    failures: list[str] = []
    stop = threading.Event()

    def load() -> None:
        interval = 1 / PER_WORKER_RATE
        next_at = time.monotonic()
        with httpx.Client(headers=HOST, timeout=30) as client:
            while not stop.is_set():
                try:
                    r = client.get(f"{gw.url}/api/x")
                    responses.append((r.status_code, r.headers.get("x-request-id"), r.headers.get("x-upstream")))
                except httpx.HTTPError as exc:
                    failures.append(repr(exc))
                # A fixed schedule keeps the rate near 100 req/s whatever one
                # request costs; a slow machine only lowers it.
                next_at += interval
                time.sleep(max(0.0, next_at - time.monotonic()))
                next_at = max(next_at, time.monotonic() - 1)

    workers = [threading.Thread(target=load) for _ in range(WORKERS)]
    started = time.monotonic()
    for worker in workers:
        worker.start()
    try:
        for generation in range(2, RELOADS + 2):
            tick = time.monotonic()
            gw.write_config(config_for(port, generation, a.address, b.address))
            status, body = gw.admin("POST", "/v1/reload")
            assert status == 200, body
            assert body["generation"] == generation
            time.sleep(max(0.0, RELOAD_INTERVAL - (time.monotonic() - tick)))
    finally:
        reload_seconds = time.monotonic() - started
        stop.set()
        for worker in workers:
            worker.join(timeout=60)
    print(f"\n{RELOADS} reloads in {reload_seconds:.1f}s, {len(responses)} requests "
          f"(about {len(responses) / reload_seconds:.0f} req/s)")

    assert reload_seconds < 240, "100 reloads took far longer than expected"
    assert not failures, failures[:5]
    assert len(responses) >= 200, "the load generator barely ran"
    assert all(status == 200 for status, _, _ in responses), [r for r in responses if r[0] != 200][:5]
    upstream_by_request = {rid: upstream for _, rid, upstream in responses}
    assert len(upstream_by_request) == len(responses), "request ids must be unique"

    entries = gw.access_log(until=lambda es: sum(e["request_id"] in upstream_by_request for e in es) >= len(responses), timeout=60)
    lines = [line for line in entries if line["request_id"] in upstream_by_request]
    assert len(lines) == len(responses), "every answered request has exactly one access-log line"
    expected_upstream = {"blue": "echo-a", "green": "echo-b"}
    generations = set()
    for line in lines:
        colour = "blue" if line["generation"] % 2 else "green"
        assert line["status"] == 200 and line["error"] is None
        assert line["route_id"] == f"route-{colour}", line
        assert line["backend_id"] == colour, line
        assert upstream_by_request[line["request_id"]] == expected_upstream[colour], line
        generations.add(line["generation"])
    assert max(generations) <= RELOADS + 1
    assert len(generations) >= 10, "the load should have seen many different generations"

    status, body = gw.admin("GET", "/v1/status")
    assert status == 200 and body["generation"] == RELOADS + 1
    assert body["last_reload"]["result"] == "ok"


class HeldStream:
    """A request that stays in flight: the echo server's `/api/events` answers
    at once (headers) and then sends three events `gap_ms` apart."""

    def __init__(self, url: str, gap_ms: int):
        self.started = threading.Event()
        self.status: int | None = None
        self.body = b""
        self.error: str | None = None
        self.thread = threading.Thread(target=self._run, args=(f"{url}/api/events?gap_ms={gap_ms}",))
        self.thread.start()

    def _run(self, url: str) -> None:
        try:
            with httpx.Client(headers=HOST, timeout=60) as client, client.stream("GET", url) as r:
                self.status = r.status_code
                self.started.set()  # headers arrived: the request is in flight
                for chunk in r.iter_bytes():
                    self.body += chunk
        except httpx.HTTPError as exc:
            self.error = repr(exc)
        finally:
            self.started.set()

    def finish(self, timeout: float = 60) -> None:
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "the stream did not finish"


def wait_for(predicate, timeout: float = 20.0, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


def test_a_reload_that_lowers_max_in_flight_applies_while_requests_are_in_flight(start_gateway, echo, port):
    upstream = echo("echo-a", quiet=True)
    # upstream_header_ms also bounds the gap between body chunks, so it must
    # exceed the 4 s gap of the held streams.
    slow_ok = {"upstream_header_ms": 30000}
    gw = start_gateway(make_config(port, [backend("echo", upstream.address)], limits={"max_in_flight": 8}, timeouts=slow_ok))
    held = [HeldStream(gw.url, gap_ms=4000) for _ in range(4)]  # in flight for about 8 s
    try:
        for stream in held:
            assert stream.started.wait(30) and stream.status == 200
        assert httpx.get(f"{gw.url}/api/x", headers=HOST).status_code == 200  # 4 < 8

        gw.write_config(make_config(port, [backend("echo", upstream.address)], limits={"max_in_flight": 2}, timeouts=slow_ok))
        status, body = gw.admin("POST", "/v1/reload")
        assert status == 200 and body["generation"] == 2

        # 4 requests are in flight and the new limit is 2: a new request is
        # refused, and the in-flight ones are not touched.
        refused = httpx.get(f"{gw.url}/api/x", headers=HOST)
        assert refused.status_code == 503
        assert all(stream.thread.is_alive() for stream in held), "the held streams ended too early for this check"
    finally:
        for stream in held:
            stream.finish()
    for stream in held:
        assert stream.error is None and stream.status == 200
        assert [part for part in stream.body.decode().split("\n\n") if part] == ["data: one", "data: two", "data: three"]

    # Once they are done, the lower limit still admits requests.
    assert wait_for(lambda: httpx.get(f"{gw.url}/api/x", headers=HOST).status_code == 200)
    lines = gw.access_log(until=lambda es: any(e["status"] == 503 for e in es))
    assert [e["error"] for e in lines if e["status"] == 503] == ["overloaded"]
    assert next(e for e in lines if e["status"] == 503)["generation"] == 2


def test_requests_pinned_to_retired_generations_finish_and_the_oldest_starts_draining(start_gateway, echo, port):
    """Four retired generations are each pinned by a request: more than the
    retained limit (3), so the oldest starts its drain. The body-filter check
    that ends such a request runs only after the 60 s grace period, so this test
    shows the state and that nothing is aborted before then; the real 60 s drain
    is `test_drain.py` (Task 8)."""
    upstream = echo("echo-a", quiet=True)
    slow_ok = {"upstream_header_ms": 30000}  # also bounds the gap between body chunks
    gw = start_gateway(make_config(port, [backend("echo", upstream.address)], timeouts=slow_ok))
    held: list[HeldStream] = []
    try:
        for generation in range(1, 5):
            held.append(HeldStream(gw.url, gap_ms=4000))  # pinned to `generation`, in flight about 8 s
            assert held[-1].started.wait(30) and held[-1].status == 200
            gw.write_config(make_config(port, [backend("echo", upstream.address)], timeouts=slow_ok))
            status, body = gw.admin("POST", "/v1/reload")
            assert status == 200 and body["generation"] == generation + 1

        retained = gw.admin("GET", "/v1/status")[1]["retained_generations"]
        by_generation = {r["generation"]: r for r in retained}
        assert sorted(by_generation) == [1, 2, 3, 4], retained
        assert all(r["pinned"] >= 1 for r in retained), retained
        assert [g for g, r in by_generation.items() if r["draining"]] == [1], retained
        assert all(stream.thread.is_alive() for stream in held), "the held streams ended too early for this check"
    finally:
        for stream in held:
            stream.finish()
    # Draining only starts a 60 s clock: no request was aborted.
    for stream in held:
        assert stream.error is None and stream.status == 200
        assert stream.body.decode().count("data: ") == 3
    # With nothing pinning them any more the janitor drops all retired generations.
    wait_for(lambda: gw.admin("GET", "/v1/status")[1]["retained_generations"] == [], timeout=30)


# V6b: state of unchanged definitions survives a reload; changed state resets
# and is reported as a `state_reset` event.

def stderr_events(gw, event: str) -> list[dict]:
    events = []
    for line in gw.log_path.read_text().splitlines():
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue  # a line still being written
        if parsed.get("event") == event:
            events.append(parsed)
    return events


def reload_ok(gw, generation: int) -> None:
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == generation, body


def test_an_unchanged_rate_limit_keeps_its_bucket_and_a_changed_one_starts_full(start_gateway, echo, port):
    upstream = echo().address
    gw = start_gateway(policy_config(port, upstream, [limit_policy("ip", "client_ip", 1, 100)], ["ip"]))
    started = time.monotonic()
    drained = sum(get(gw).status_code == 200 for _ in range(105))
    # Burst 100 plus 1 token per second refilled while the 105 requests ran
    # (a slow CI runner takes several seconds for them).
    assert drained <= 100 + int(time.monotonic() - started) + 1, drained

    same = policy_config(port, upstream, [limit_policy("ip", "client_ip", 1, 100)], ["ip"])
    same["spec"]["timeouts"]["idle_ms"] = 61000  # a real change elsewhere
    gw.write_config(same)
    reload_ok(gw, 2)
    allowed = sum(get(gw).status_code == 200 for _ in range(100))
    elapsed = time.monotonic() - started
    # Refill is 1 token per second: a carried bucket allows about `elapsed`
    # more; a fresh one would allow all 100. Burst 100 keeps the two apart
    # while the reload and the requests take under about 98 s.
    assert allowed <= int(elapsed) + 2, (allowed, elapsed)
    assert not stderr_events(gw, "state_reset")

    gw.write_config(policy_config(port, upstream, [limit_policy("ip", "client_ip", 1, 110)], ["ip"]))
    reload_ok(gw, 3)
    assert sum(get(gw).status_code == 200 for _ in range(110)) >= 100
    resets = stderr_events(gw, "state_reset")
    assert [(e["kind"], e["id"]) for e in resets] == [("rate_limit", "ip")], resets
    assert "endpoint" not in resets[0], "only an upstream_health reset names an endpoint"


def test_a_changed_health_block_writes_one_state_reset_per_endpoint(start_gateway, echo, port):
    """E3: an endpoint whose health key changed is reset, and its line names
    the endpoint as written in `address`."""
    upstream = echo().address

    def config(ejection_ms: int) -> dict:
        doc = make_config(port, [backend("echo", upstream)])
        doc["spec"]["backends"][0]["health"] = {
            "passive": {"consecutive_failures": 5, "ejection_ms": ejection_ms},
        }
        return doc

    gw = start_gateway(config(30000))
    gw.write_config(config(31000))
    reload_ok(gw, 2)
    wait_for(lambda: stderr_events(gw, "state_reset"))
    resets = stderr_events(gw, "state_reset")
    assert resets == [{
        "level": "info", "event": "state_reset",
        "kind": "upstream_health", "id": "echo", "endpoint": upstream,
    }], resets


def test_an_unchanged_jwks_cache_is_not_refetched(start_gateway, echo, port, jwks, trust, signing_key):
    upstream = echo().address
    gw = start_gateway(policy_config(port, upstream, [jwt_policy(jwks.url)], ["jwt"]), env=trust)
    token = signing_key.token()
    wait_for(lambda: get(gw, token).status_code == 200)
    fetches = jwks.fetches

    same = policy_config(port, upstream, [jwt_policy(jwks.url)], ["jwt"])
    same["spec"]["timeouts"]["idle_ms"] = 61000
    gw.write_config(same)
    reload_ok(gw, 2)
    assert get(gw, token).status_code == 200, "keys carried over: no 503 window"
    time.sleep(1.5)  # a refetch would have happened by now
    assert jwks.fetches == fetches
    assert not stderr_events(gw, "state_reset")


def jwks_age(gw) -> float | None:
    for line in gw.metrics().splitlines():
        if line.startswith('gatewayd_jwks_age_seconds{policy="jwt"} '):
            return float(line.rsplit(" ", 1)[1])
    return None


def test_jwks_age_follows_a_carried_cache_and_the_registry_refresh(start_gateway, echo, port, jwks, trust, signing_key):
    """V6b x V7: a carried cache keeps its `jwks_age_seconds` across a reload
    (no refetch, no reset to 0), and the process-wide refresher's next fetch
    of that cache resets the age, once per refresh period."""
    upstream = echo().address

    def config(idle_ms: int) -> dict:
        doc = policy_config(port, upstream, [jwt_policy(jwks.url, refresh_seconds=10)], ["jwt"])
        doc["spec"]["timeouts"]["idle_ms"] = idle_ms
        return doc

    gw = start_gateway(config(60000), env=trust)
    token = signing_key.token()
    wait_for(lambda: get(gw, token).status_code == 200)
    fetches = jwks.fetches
    wait_for(lambda: (jwks_age(gw) or 0) >= 1.0)
    before = jwks_age(gw)

    gw.write_config(config(61000))
    reload_ok(gw, 2)
    after = jwks_age(gw)
    assert jwks.fetches == fetches, "a carried cache is not refetched by a reload"
    assert after is not None and after >= before, (before, after)

    # The registry refreshes the carried cache once its 10 s period is up.
    wait_for(lambda: jwks.fetches > fetches, timeout=20)
    wait_for(lambda: (jwks_age(gw) or 99) < after)
    assert jwks.fetches == fetches + 1, "one task per cache: one fetch per period"


def test_state_reset_lines_follow_the_log_level_the_reload_applies(start_gateway, echo, port):
    """One `state_reset` line per reset, written at `info` through the level
    filter, after the reload has applied its own `log_level`."""
    upstream = echo().address

    def config(burst_a: int, burst_b: int, level: str) -> dict:
        policies = [limit_policy("a", "client_ip", 1, burst_a), limit_policy("b", "client_ip", 1, burst_b)]
        doc = policy_config(port, upstream, policies, ["a", "b"])
        doc["spec"]["telemetry"]["log_level"] = level
        return doc

    gw = start_gateway(config(50, 50, "info"))
    # Policy `a` changes and the level becomes `warn`: `a` is reset, but its
    # line is filtered by the level this reload applies.
    gw.write_config(config(51, 50, "warn"))
    reload_ok(gw, 2)
    # Policy `b` changes and the level is back to `info`: exactly one line,
    # for `b`. (Filtering by the previous level would log `a` instead.)
    gw.write_config(config(51, 51, "info"))
    reload_ok(gw, 3)
    wait_for(lambda: any(e.get("generation") == 3 for e in stderr_events(gw, "reload")))
    resets = stderr_events(gw, "state_reset")
    assert [(e["level"], e["kind"], e["id"]) for e in resets] == [("info", "rate_limit", "b")], resets


def test_a_new_unreachable_jwks_url_is_published_and_fails_closed(start_gateway, echo, port, ca, trust, signing_key):
    issued = ca.issue("gone", ["localhost"])
    gone = JwksServer(issued.cert_file, issued.key_file, [signing_key])
    gone.stop()  # the URL now refuses connections
    upstream = echo().address
    gw = start_gateway(make_config(port, [backend("echo", upstream)]), env=trust)
    gw.write_config(policy_config(port, upstream, [jwt_policy(gone.url)], ["jwt"]))
    started = time.monotonic()
    reload_ok(gw, 2)
    assert time.monotonic() - started < 15, "bounded by the 5 s prefetch"
    response = get(gw, signing_key.token())
    assert response.status_code == 503
    assert response.json()["code"] == "jwks_unavailable"


def test_lua_plugin_config_changes_apply_and_the_executor_is_reused(start_gateway, echo, port):
    root = str(REPO / "plugins" / "lua")

    def config(value: str, threads: int = 2) -> dict:
        executor = {"threads": threads, "queue_capacity": 64, "queue_timeout_ms": 1000}
        return with_plugin(
            make_config(port, [backend("echo", upstream)]), root, "add-header", {"value": value}, executor
        )

    def seen() -> list[str]:
        r = httpx.get(f"{gw.url}/api/x", headers=HOST)
        assert r.status_code == 200, r.text
        return [v for k, v in upstream_headers(r) if k == "x-gateway"]

    upstream = echo().address
    gw = start_gateway(config("blue"))
    assert seen() == ["blue"]

    # Only the plugin `config` changes: the executor is shared (no reset)
    # and the new generation passes the new config.
    gw.write_config(config("green"))
    reload_ok(gw, 2)
    assert seen() == ["green"]
    assert not [e for e in stderr_events(gw, "state_reset") if e["kind"] == "lua_pool"]

    # Executor sizing changes: a new executor, reported once.
    gw.write_config(config("green", threads=3))
    reload_ok(gw, 3)
    assert seen() == ["green"]
    resets = [e for e in stderr_events(gw, "state_reset") if e["kind"] == "lua_pool"]
    assert [e["id"] for e in resets] == ["lua_executor"], resets


def test_a_reload_changes_trusted_proxies_for_the_next_request_without_a_restart(start_gateway, echo, port):
    upstream = echo().address
    untrusted = make_config(port, [backend("echo", upstream)])
    untrusted["spec"]["listeners"][0]["client_ip"] = {"trusted_proxies": ["192.0.2.0/24"]}
    gw = start_gateway(untrusted)
    pid = gw.proc.pid
    spoof = {"host": "api.localhost", "x-forwarded-for": "203.0.113.7"}

    def seen(path: str) -> list[str]:
        r = httpx.get(f"{gw.url}{path}", headers=spoof, timeout=10)
        return [v for k, v in r.json()["headers"] if k == "x-forwarded-for"]

    assert seen("/api/before") == ["127.0.0.1"]
    trusted = make_config(port, [backend("echo", upstream)])
    trusted["spec"]["listeners"][0]["client_ip"] = {"trusted_proxies": ["127.0.0.1/32"]}
    gw.write_config(trusted)
    reload_ok(gw, 2)
    assert seen("/api/after") == ["203.0.113.7, 127.0.0.1"]
    lines = gw.access_log(until=lambda e: any(l["path"] == "/api/after" for l in e))
    after = next(l for l in lines if l["path"] == "/api/after")
    assert (after["generation"], after["client_ip"], after["peer_ip"]) == (2, "203.0.113.7", "127.0.0.1")
    # Hot: same process, no restart_required problem, no state reset.
    assert gw.proc.pid == pid and gw.proc.poll() is None
    assert not stderr_events(gw, "state_reset")

    # Removing client_ip again makes the peer the client for the next request.
    gw.write_config(make_config(port, [backend("echo", upstream)]))
    reload_ok(gw, 3)
    assert seen("/api/removed") == ["127.0.0.1"]
