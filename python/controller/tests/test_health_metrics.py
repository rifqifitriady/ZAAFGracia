from __future__ import annotations

import asyncio
import json

import pytest
from gateway_distributor.codes import TEMPORARY_NACK_CODES

from gateway_controller import health
from gateway_controller.metrics import APPLY_CODES, MAX_SERIES, ControllerMetrics, Registry


def test_counter_gauge_and_histogram_render_as_prometheus_text() -> None:
    registry = Registry()
    requests = registry.counter("demo_requests_total", "Requests.", ("code",))
    depth = registry.gauge("demo_depth", "Depth.")
    latency = registry.histogram("demo_seconds", "Latency.")
    requests.inc(code="200")
    requests.inc(2, code="200")
    depth.set(7)
    latency.observe(0.02)
    latency.observe(3.0)
    text = registry.render()
    assert "# TYPE demo_requests_total counter\n" in text
    assert 'demo_requests_total{code="200"} 3\n' in text
    assert "demo_depth 7\n" in text
    assert 'demo_seconds_bucket{le="0.025"} 1\n' in text
    assert 'demo_seconds_bucket{le="2.5"} 1\n' in text
    assert 'demo_seconds_bucket{le="5.0"} 2\n' in text
    assert 'demo_seconds_bucket{le="+Inf"} 2\n' in text
    assert "demo_seconds_count 2\n" in text
    assert text.endswith("\n")


def test_a_value_outside_a_closed_set_becomes_other() -> None:
    registry = Registry()
    family = registry.counter("demo_total", "Demo.", ("reason",), {"reason": ("a", "b")})
    family.inc(reason="a")
    family.inc(reason="free text with a name")
    family.inc(reason="another free text")
    text = registry.render()
    assert 'demo_total{reason="a"} 1' in text
    assert 'demo_total{reason="other"} 2' in text
    assert "free text" not in text


def test_the_wrong_label_names_are_a_programming_error() -> None:
    registry = Registry()
    family = registry.counter("demo_total", "Demo.", ("reason",))
    with pytest.raises(TypeError):
        family.inc(why="x")
    with pytest.raises(ValueError, match="registered twice"):
        registry.counter("demo_total", "Again.")


def test_label_values_are_escaped() -> None:
    registry = Registry()
    registry.gauge("demo_info", "Info.", ("version",)).set(1, version='a"b\\c\nd')
    assert 'demo_info{version="a\\"b\\\\c\\nd"} 1' in registry.render()


def test_the_series_cap_drops_new_series_and_counts_them() -> None:
    metrics = ControllerMetrics("0.1.0")
    open_ended = metrics.registry.gauge("demo_many", "Many.", ("name",))
    room = MAX_SERIES - metrics.registry.series_count()
    for index in range(room + 50):
        open_ended.set(1, name=f"n{index}")
    assert metrics.registry.series_count() == MAX_SERIES
    assert "gateway_controller_series_dropped_total 50\n" in metrics.render()
    open_ended.set(2, name="n0")  # an existing series is still updated
    assert 'demo_many{name="n0"} 2' in metrics.render()


def test_the_controller_families_are_present_from_the_start() -> None:
    text = ControllerMetrics("0.1.0").render()
    assert 'gateway_controller_info{version="0.1.0",gatewayd_version="unknown"} 1' in text  # until the check program answers
    for name in ("leader", "queue_depth", "queue_retries_total", "queue_dropped_total", "relists_total", "watch_restarts_total"):
        assert f"# TYPE gateway_controller_{name} " in text


def test_the_info_metric_keeps_one_series_when_the_check_program_version_changes() -> None:
    metrics = ControllerMetrics("0.1.0")
    metrics.set_gatewayd_version("0.2.0")
    metrics.set_gatewayd_version("0.2.1")
    info = [line for line in metrics.render().splitlines() if line.startswith("gateway_controller_info{")]
    assert info == ['gateway_controller_info{version="0.1.0",gatewayd_version="0.2.1"} 1']


async def fetch(port: int, request: bytes) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines[1:])}
    return int(lines[0].split(" ")[1]), headers, body


def test_the_endpoints() -> None:
    async def scenario() -> None:
        found: list[str] = []

        async def reasons() -> list[str]:
            return list(found)

        server = await health.start("127.0.0.1", 0, reasons, lambda: "demo 1\n")
        port = server.sockets[0].getsockname()[1]
        try:
            status, _, body = await fetch(port, b"GET /health/live HTTP/1.1\r\n\r\n")
            assert (status, json.loads(body)) == (200, {"status": "live"})
            status, _, body = await fetch(port, b"GET /health/ready HTTP/1.1\r\n\r\n")
            assert (status, json.loads(body)) == (200, {"status": "ready"})
            found.append("api_unreachable")
            status, _, body = await fetch(port, b"GET /health/ready HTTP/1.1\r\n\r\n")
            assert (status, json.loads(body)) == (503, {"status": "not_ready", "reasons": ["api_unreachable"]})
            status, headers, body = await fetch(port, b"GET /metrics HTTP/1.1\r\n\r\n")
            assert (status, body) == (200, b"demo 1\n")
            assert headers["content-type"].startswith("text/plain")
            assert (await fetch(port, b"POST /metrics HTTP/1.1\r\n\r\n"))[0] == 405
            assert (await fetch(port, b"GET /other HTTP/1.1\r\n\r\n"))[0] == 404
            assert (await fetch(port, b"GET /health/live?x=1 HTTP/1.1\r\n\r\n"))[0] == 404
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_a_failing_readiness_check_is_a_503_and_a_flood_of_connections_is_refused() -> None:
    async def scenario() -> None:
        async def reasons() -> list[str]:
            raise RuntimeError("bug")

        server = await health.start("127.0.0.1", 0, reasons, lambda: "demo 1\n")
        port = server.sockets[0].getsockname()[1]
        idle: list[asyncio.StreamWriter] = []
        try:
            status, _, body = await fetch(port, b"GET /health/ready HTTP/1.1\r\n\r\n")
            assert (status, json.loads(body)) == (503, {"status": "not_ready", "reasons": ["internal_error"]})
            for _ in range(health.MAX_CONNECTIONS):  # connections that send nothing hold a slot for up to 5 s
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                idle.append(writer)
            await asyncio.sleep(0.1)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            assert await asyncio.wait_for(reader.read(), 2) == b""  # refused: closed at once, no answer
            writer.close()
        finally:
            for writer in idle:
                writer.close()
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_counters_keep_full_precision_above_a_million() -> None:
    registry = Registry()
    counter = registry.counter("demo_total", "Demo.")
    counter.inc(1234567)
    counter.inc(0.5)
    text = registry.render()
    assert "demo_total 1234567.5\n" in text
    other = Registry()
    other.counter("big_total", "Big.").inc(12345678)
    assert "big_total 12345678\n" in other.render()


def test_the_reason_list_is_closed() -> None:
    for reason in ("class_claimed", "ledger_unavailable", "validator_unavailable"):
        assert reason in health.REASONS
    assert len(set(health.REASONS)) == len(health.REASONS)


def test_every_temporary_nack_code_has_its_own_apply_result_label() -> None:
    assert set(TEMPORARY_NACK_CODES) <= set(APPLY_CODES)
    metrics = ControllerMetrics("0.1.0")
    metrics.apply_results.inc(status="nack", code="CREDENTIALS_PENDING")
    assert 'gateway_controller_apply_results_total{status="nack",code="CREDENTIALS_PENDING"} 1' in metrics.render()


def test_the_controller_families_exist_and_200_sets_stay_under_the_series_cap() -> None:
    metrics = ControllerMetrics("0.1.0")
    text = metrics.render()
    for name in ("source_healthy", "ledger_cas_conflicts_total", "ledger_behind_nodes_total", "secret_reads_total", "streams_open", "streams_refused_total",
                 "apply_results_total", "status_writes_total", "ownership_conflicts_total", "node_superseded_total", "snapshots_installed_total", "tls_secrets_loaded"):
        assert f"# TYPE gateway_controller_{name} " in text
    for number in range(200):  # the per-set gauges are the only open-ended labels
        metrics.set_generation.set(number, set=f"team-{number}/gw")
        metrics.set_ready_nodes.set(1, set=f"team-{number}/gw")
    for reason in ("not_leading", "lease_stale", "informers_not_synced", "crd_missing", "api_unreachable", "ledger_unavailable", "validator_unavailable", "informer_overflow", "config_invalid"):
        metrics.source_unhealthy_reason.set(1, reason=reason)
    for status in ("ack", "nack"):
        for code in ("none", "RESTART_REQUIRED", "RELOAD_BUSY", "PREPARE_TIMEOUT", "NOT_READY", "EPOCH_STALE", "GENERATION_STALE", "GENERATION_CONFLICT", "SOURCE_CHANGED",
                     "SOURCE_KIND_MISMATCH", "CAPABILITY_MISSING", "SECRET_INVALID", "TLS_INVALID", "ENVELOPE_INVALID", "INVALID_VALUE", "SCHEMA_VIOLATION", "free text"):
            metrics.apply_results.inc(status=status, code=code)
    metrics.render()
    assert metrics.registry.series_count() < MAX_SERIES
    assert metrics.registry.series_dropped == 0
    assert 'code="free text"' not in metrics.render()
