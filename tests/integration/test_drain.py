"""Drain of retired generations and readiness during shutdown (V6a)."""

from __future__ import annotations

import signal
import time
from contextlib import ExitStack

from conftest import backend, make_config
from test_streams import ws_connect

# 30 s upstream_header_ms: the default 3 s cuts gaps between upstream body
# chunks of non-stream requests (existing V3 behaviour).
LONG_STREAMS = {"upstream_header_ms": 30000, "stream_idle_ms": 120000}


def wait_for(predicate, timeout: float = 20.0, interval: float = 0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


def test_a_generation_beyond_the_retained_limit_drains_after_60s(start_gateway, ws_upstream, port):
    config = make_config(port, [backend("ws", ws_upstream.address)], timeouts=LONG_STREAMS)
    gw = start_gateway(config)
    # Only retired generations that a request still pins count towards the
    # retained limit (unpinned ones are swept within a second). So hold one
    # WebSocket per generation: after four reloads generations 1-4 are retired
    # and pinned, and the oldest one is beyond the newest 3.
    with ExitStack() as stack:
        sockets = []
        for idle in (61000, 62000, 63000, 64000):
            ws = stack.enter_context(ws_connect(gw))
            ws.send("pinned")
            assert ws.recv(timeout=5) == "pinned"
            sockets.append(ws)
            gw.write_config(make_config(port, [backend("ws", ws_upstream.address)],
                                        timeouts={**LONG_STREAMS, "idle_ms": idle}))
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
