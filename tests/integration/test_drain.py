"""Drain of retired generations and readiness during shutdown (V6a)."""

from __future__ import annotations

import signal
import threading
import time
from contextlib import ExitStack

import httpx

from conftest import backend, make_config
from test_streams import ws_connect

# 30 s upstream_header_ms: the default 3 s cuts gaps between upstream body
# chunks of non-stream requests (existing V3 behaviour).
LONG_STREAMS = {"upstream_header_ms": 30000, "stream_idle_ms": 120000}
HOST = {"host": "api.localhost"}
EVENT_GAP_MS = 40000  # SSE events at about 0, 40 and 80 s; the drain cuts the third
UPLOAD_SECONDS = 110  # a client that uploads for longer than the drain takes to cut it


def wait_for(predicate, timeout: float = 20.0, interval: float = 0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


def config_with_echo(port: int, ws_address: str, echo_address: str, **timeouts) -> dict:
    """WebSocket route `/api/ws` plus `/api/events` (SSE) and `/api/upload`
    routed to the echo server, so one gateway carries all three kinds of
    long-lived request: client and server push, server push only, client push
    only."""
    config = make_config(
        port,
        [backend("ws", ws_address), backend("echo", echo_address)],
        timeouts={**LONG_STREAMS, **timeouts},
        path_prefix="/api/ws",
    )
    route = config["spec"]["routes"][0]
    for route_id, prefix in (("events", "/api/events"), ("upload", "/api/upload")):
        extra = {**route, "id": route_id}
        extra["matches"] = [{**route["matches"][0], "path": {"type": "PathPrefix", "value": prefix}}]
        extra["action"] = {"type": "forward", "backend_refs": [{"backend_id": "echo", "weight": 1}]}
        config["spec"]["routes"].append(extra)
    return config


class SseClient:
    """A server-push stream that sends nothing after its request: only the
    `response_body_filter` check can cut it."""

    def __init__(self, url: str):
        self.body = b""
        self.error: str | None = None
        self.ended_at: float | None = None
        self.thread = threading.Thread(target=self._run, args=(f"{url}/api/events?gap_ms={EVENT_GAP_MS}",))
        self.thread.start()

    def _run(self, url: str) -> None:
        try:
            headers = {**HOST, "accept": "text/event-stream"}
            with httpx.Client(headers=headers, timeout=120) as client, client.stream("GET", url) as r:
                assert r.status_code == 200
                for chunk in r.iter_raw():
                    self.body += chunk
        except httpx.HTTPError as exc:
            self.error = repr(exc)
        finally:
            self.ended_at = time.monotonic()


class UploadClient:
    """A client-push request: a chunked POST that sends a small chunk every
    second and receives nothing until it ends (the echo server replies after
    the whole body). Only the `request_body_filter` check can cut it."""

    def __init__(self, url: str):
        self.status: int | None = None
        self.error: str | None = None
        self.ended_at: float | None = None
        self.sending = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(f"{url}/api/upload",))
        self.thread.start()

    def _chunks(self):
        for _ in range(UPLOAD_SECONDS):
            self.sending.set()
            yield b"x" * 64
            time.sleep(1)

    def _run(self, url: str) -> None:
        try:
            with httpx.Client(headers=HOST, timeout=120) as client:
                self.status = client.post(url, content=self._chunks()).status_code
        except httpx.HTTPError as exc:
            self.error = repr(exc)
        finally:
            self.ended_at = time.monotonic()


def test_a_generation_beyond_the_retained_limit_drains_after_60s(start_gateway, ws_upstream, echo, port):
    upstream = echo("echo-a", quiet=True)
    gw = start_gateway(config_with_echo(port, ws_upstream.address, upstream.address))
    # Only retired generations that a request still pins count towards the
    # retained limit (unpinned ones are swept within a second). So hold one
    # WebSocket per generation: after four reloads generations 1-4 are retired
    # and pinned, and the oldest one is beyond the newest 3.
    with ExitStack() as stack:
        # Two requests on generation 1 that never send (SSE) or never receive
        # (upload) while the drain runs; the WebSocket below does both.
        sse = SseClient(gw.url)
        upload = UploadClient(gw.url)
        # Both are in flight (and pinned to generation 1) before the first reload.
        wait_for(lambda: b"data: one" in sse.body and upload.sending.is_set(), timeout=10)
        sockets = []
        for idle in (61000, 62000, 63000, 64000):
            ws = stack.enter_context(ws_connect(gw))
            ws.send("pinned")
            assert ws.recv(timeout=5) == "pinned"
            sockets.append(ws)
            gw.write_config(config_with_echo(port, ws_upstream.address, upstream.address, idle_ms=idle))
            assert gw.admin("POST", "/v1/reload")[0] == 200
        drain_started = time.monotonic()
        retained = {r["generation"]: r for r in gw.admin("GET", "/v1/status")[1]["retained_generations"]}
        assert retained[1]["draining"] is True and retained[1]["pinned"] >= 1
        assert not any(retained[g]["draining"] for g in (2, 3, 4)), retained
        # Keep the draining stream busy so stream_idle_ms never ends it: only
        # the drain can. The other three stay idle and must survive.
        oldest = sockets[0]
        closed_after = None
        while time.monotonic() - drain_started < 120:
            try:
                oldest.send("tick")
                oldest.recv(timeout=5)
            except Exception:
                closed_after = time.monotonic() - drain_started
                break
            time.sleep(1)
        assert closed_after is not None, "the drained stream was not closed"
        assert 55 <= closed_after <= 90, closed_after
        sockets[1].send("still here")
        assert sockets[1].recv(timeout=5) == "still here"
        # Server push only: events at 0, 40 and 80 s; the third is the first
        # chunk after the drain deadline, so the stream ends with two events.
        sse.thread.join(120)
        assert not sse.thread.is_alive(), "the SSE stream was not cut"
        sse_after = sse.ended_at - drain_started
        assert 55 <= sse_after <= 90, sse_after
        assert sse.body == b"data: one\n\ndata: two\n\n", (sse.body, sse.error)
        # Client push only: cut at the next chunk after the deadline, not at
        # the end of the upload.
        upload.thread.join(120)
        assert not upload.thread.is_alive(), "the upload was not cut"
        upload_after = upload.ended_at - drain_started
        assert 55 <= upload_after <= 90, (upload_after, upload.status, upload.error)
        assert upload.status in (None, 503), upload.status
    # All three cut requests were logged with the drain as the cause, on generation 1.
    def drained(entries):
        return [e for e in entries if e["error"] == "generation_drained" and e["generation"] == 1]

    entries = gw.access_log(until=lambda e: len(drained(e)) >= 3)
    assert {e["path"] for e in drained(entries)} == {"/api/ws", "/api/events", "/api/upload"}, entries
    wait_for(lambda: all(r["generation"] != 1 for r in gw.admin("GET", "/v1/status")[1]["retained_generations"]))
    wait_for(lambda: '"event":"generation_drained"' in gw.log_path.read_text())


def test_sigterm_turns_readiness_to_503(start_gateway, echo, port):
    gw = start_gateway(make_config(port, [backend("echo", echo().address)]))
    assert gw.admin("GET", "/health/ready")[0] == 200
    gw.proc.send_signal(signal.SIGTERM)
    status, body = wait_for(lambda: (lambda r: r if r[0] == 503 else None)(gw.admin("GET", "/health/ready")), timeout=10)
    assert body == {"ready": False, "reasons": ["shutting_down"]}
    assert gw.admin("POST", "/v1/reload")[1]["code"] == "shutting_down"
    gw.proc.kill()  # skip the 55 s grace period


def config_with_old_route(port: int, api_address: str, old_address: str) -> dict:
    """Route `api` (`/api`) to backend `echo`, and route `old` (`/old`) to
    backend `old`; the reload in the test below removes `old` and its backend."""
    config = make_config(port, [backend("echo", api_address), backend("old", old_address)])
    route = config["spec"]["routes"][0]
    old = {**route, "id": "old"}
    old["matches"] = [{**route["matches"][0], "path": {"type": "PathPrefix", "value": "/old"}}]
    old["action"] = {"type": "forward", "backend_refs": [{"backend_id": "old", "weight": 1}]}
    config["spec"]["routes"].append(old)
    return config


def test_removed_route_series_are_pruned_after_the_drain_not_at_publish(start_gateway, echo, port):
    """V6 × V7 wiring: a reload that removes a route keeps its series while a
    request still pins the old generation, prunes them once the janitor drops
    that generation, and `gatewayd_retained_generations` follows the tracker."""
    from test_telemetry import sample, scrape_until

    api, old = echo("echo-a"), echo("echo-b")
    gw = start_gateway(config_with_old_route(port, api.address, old.address))
    old_route = 'gatewayd_request_duration_seconds_count{route="old"}'
    old_backend = 'gatewayd_upstream_response_seconds_count{backend="old"}'
    api_route = 'gatewayd_request_duration_seconds_count{route="api"}'
    with httpx.Client(headers=HOST, timeout=10) as client:
        assert client.get(f"{gw.url}/api/a").status_code == 200
        assert client.get(f"{gw.url}/old/a").status_code == 200
        text = scrape_until(gw, lambda t: sample(t, old_route) == 1 and sample(t, api_route) == 1)
        assert sample(text, old_backend) == 1, text

        # An SSE stream on generation 1 pins it across the reload.
        with client.stream("GET", f"{gw.url}/api/events?gap_ms=1500", headers={"accept": "text/event-stream"}) as r:
            lines = r.iter_lines()  # keep a reference: dropping it closes the stream
            next(lines)
            new = make_config(port, [backend("echo", api.address)])
            gw.write_config(new)
            status, body = gw.admin("POST", "/v1/reload")
            assert status == 200 and body["generation"] == 2, body
            text = scrape_until(gw, lambda t: sample(t, "gatewayd_retained_generations") == 1)
            assert sample(text, "gatewayd_retained_generations") == 1, text
            # Two janitor ticks: nothing is dropped while generation 1 is
            # pinned, so the removed route's series must still be there.
            time.sleep(2.5)
            status, body = gw.admin("GET", "/v1/status")
            assert [g["generation"] for g in body["retained_generations"]] == [1], body
            text = gw.metrics()
            assert sample(text, old_route) == 1, "pruned at publish, before the drain"
            assert sample(text, old_backend) == 1, "pruned at publish, before the drain"
            assert sample(text, "gatewayd_retained_generations") == 1, text

        # The stream is closed: the janitor drops generation 1 and prunes.
        text = scrape_until(
            gw,
            lambda t: sample(t, "gatewayd_retained_generations") == 0 and sample(t, old_route) is None,
        )
        assert sample(text, "gatewayd_retained_generations") == 0, text
        assert 'route="old"' not in text, text
        assert 'backend="old"' not in text, text
        # Series of the route and backend that survive the reload stay.
        assert sample(text, api_route) == 2, text
        assert sample(text, 'gatewayd_upstream_response_seconds_count{backend="echo"}') == 2, text

    wait_for(lambda: '"event":"generation_drained"' in gw.log_path.read_text())
    drained = [line for line in gw.lines() if line.get("event") == "generation_drained"]
    assert [line["generation"] for line in drained] == [1], drained


def test_a_reload_applies_log_level_and_reload_events_follow_it(start_gateway, echo, port):
    """`config_published` applies the reloaded `log_level` to access-log and
    event lines alike."""
    up = echo()
    config = make_config(port, [backend("echo", up.address)])
    gw = start_gateway(config)
    warn = make_config(port, [backend("echo", up.address)], telemetry={"log_level": "warn"})
    gw.write_config(warn)
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2, body
    with httpx.Client(headers=HOST, timeout=10) as client:
        assert client.get(f"{gw.url}/api/quiet").status_code == 200
        assert client.get(f"{gw.url}/nope").status_code == 404
    entries = gw.access_log(until=lambda e: any(x["path"] == "/nope" for x in e))
    assert [e["path"] for e in entries] == ["/nope"], entries

    gw.write_config(make_config(port, [backend("echo", up.address)]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 3, body
    # Generation 2's own `reload` line (info) was filtered by the warn level
    # it applied; generation 3's, at info again, is written.
    wait_for(lambda: any(line.get("generation") == 3 for line in gw.lines() if line.get("event") == "reload"))
    reloads = [line["generation"] for line in gw.lines() if line.get("event") == "reload"]
    assert reloads == [3], reloads
