"""100 reloads at about 100 requests per second without errors (V6a, NFR-04)."""

from __future__ import annotations

import threading
import time

import httpx

from conftest import backend, make_config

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
