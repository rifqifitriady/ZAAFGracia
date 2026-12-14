from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

from conftest import BASE_URL, EXAMPLE_CONFIG, FAST_HASHER, PORT, sign_in_and_change_password

SAMPLE = (Path(__file__).parent / "data" / "v7-metrics-sample.txt").read_text()


def scaled(factor: float) -> str:
    out = []
    for line in SAMPLE.splitlines():
        if line.startswith("gatewayd_") and not line.startswith(("gatewayd_build_info", "gatewayd_in_flight")):
            name, value = line.rsplit(" ", 1)
            out.append(f"{name} {float(value) * factor:g}")
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def make(tmp_path: Path, gatewayd_bin: Path, clock, telemetry: dict | None, answers: list[str]):
    from fastapi.testclient import TestClient

    from zaaf_console.app import Settings, create_app

    base = copy.deepcopy(json.loads(EXAMPLE_CONFIG.read_text()))
    if telemetry is None:
        base["spec"].pop("telemetry", None)
    else:
        base["spec"]["telemetry"] = telemetry
    calls: list[tuple[str, int]] = []

    async def fetch(host: str, port: int) -> str:
        calls.append((host, port))
        return answers.pop(0)

    settings = Settings(config_path=EXAMPLE_CONFIG, base=base, gatewayd=gatewayd_bin, state_dir=tmp_path / "state",
                        port=PORT, static_dir=None)
    client = TestClient(create_app(settings, hasher=FAST_HASHER, clock=clock, traffic_fetch=fetch), base_url=BASE_URL)
    sign_in_and_change_password(client)
    return client, calls


def test_traffic_needs_a_session(make_client) -> None:
    assert make_client().get("/api/runtime/traffic").status_code == 401


def test_traffic_needs_the_default_password_changed(make_client) -> None:
    from conftest import sign_in

    client = make_client()
    assert sign_in(client).status_code == 200
    assert client.get("/api/runtime/traffic").status_code == 403


def test_no_telemetry_is_reported_not_faked(tmp_path, gatewayd_bin, clock) -> None:
    client, calls = make(tmp_path, gatewayd_bin, clock, None, [])
    assert client.get("/api/runtime/traffic").json() == {"available": False, "reason": "telemetry_disabled"}
    assert calls == []


def test_non_loopback_metrics_address_is_never_scraped(tmp_path, gatewayd_bin, clock) -> None:
    client, calls = make(tmp_path, gatewayd_bin, clock, {"metrics_address": "0.0.0.0:9090", "log_level": "info"}, [])
    assert client.get("/api/runtime/traffic").json()["reason"] == "metrics_not_loopback"
    assert calls == []


def test_port_zero_cannot_be_scraped(tmp_path, gatewayd_bin, clock) -> None:
    client, calls = make(tmp_path, gatewayd_bin, clock, {"metrics_address": "127.0.0.1:0", "log_level": "info"}, [])
    assert client.get("/api/runtime/traffic").json()["reason"] == "metrics_port_unknown"
    assert calls == []


def test_first_answer_is_warming_up_then_real_numbers(tmp_path, gatewayd_bin, clock) -> None:
    client, calls = make(tmp_path, gatewayd_bin, clock, {"metrics_address": "127.0.0.1:19090", "log_level": "info"},
                         [scaled(1), scaled(2)])
    assert client.get("/api/runtime/traffic?window=5m").json() == {"available": False, "reason": "warming_up"}
    assert calls == [("127.0.0.1", 19090)]
    asyncio.run(client.app.state.services.traffic.scrape_once())  # the poller's next tick
    body = client.get("/api/runtime/traffic?window=5m").json()
    assert body["available"] is True and body["window_s"] == 300 and body["reason"] is None
    api = next(r for r in body["routes"] if r["route_id"] == "api")
    assert api["ratio_4xx"] == 3 / 21 and api["ratio_5xx"] == 2 / 21 and api["p95_ms"] > 0
    flaky = next(b for b in body["backends"] if b["backend_id"] == "flaky")
    assert flaky["ratio_error"] == 1.0 and flaky["ratio_5xx"] == 0.0 and flaky["ratio_4xx"] == 0.0 and flaky["p95_ms"] is None
    assert "ratio_error" not in api
    assert set(api["series"]) == {"t", "rps", "p95_ms", "p95_capped", "ratio_4xx", "ratio_5xx"}
    assert set(flaky["series"]) == {"t", "rps", "p95_ms", "p95_capped", "ratio_4xx", "ratio_5xx", "ratio_error"}


def test_default_window_is_five_minutes(tmp_path, gatewayd_bin, clock) -> None:
    client, _ = make(tmp_path, gatewayd_bin, clock, {"metrics_address": "127.0.0.1:19090", "log_level": "info"},
                     [scaled(1), scaled(2)])
    client.get("/api/runtime/traffic")
    asyncio.run(client.app.state.services.traffic.scrape_once())
    assert client.get("/api/runtime/traffic").json()["window_s"] == 300


def test_unknown_window_is_400(tmp_path, gatewayd_bin, clock) -> None:
    client, _ = make(tmp_path, gatewayd_bin, clock, None, [])
    response = client.get("/api/runtime/traffic?window=2h")
    assert response.status_code == 400 and response.json()["code"] == "invalid_window"


def test_a_capped_p95_reaches_the_api(tmp_path, gatewayd_bin, clock) -> None:
    def text(slow: int) -> str:
        buckets = "".join(f'gatewayd_request_duration_seconds_bucket{{route="slow",le="{le}"}} {n}\n'
                          for le, n in (("0.005", 0), ("30", 0), ("+Inf", slow)))
        return f'gatewayd_requests_total{{route="slow",status_class="2xx",error="none"}} {slow}\n' + buckets

    client, _ = make(tmp_path, gatewayd_bin, clock, {"metrics_address": "127.0.0.1:19090", "log_level": "info"},
                     [text(0), text(10)])
    client.get("/api/runtime/traffic")
    asyncio.run(client.app.state.services.traffic.scrape_once())
    body = client.get("/api/runtime/traffic").json()
    slow = next(r for r in body["routes"] if r["route_id"] == "slow")
    assert slow["p95_ms"] == 30_000.0 and slow["p95_capped"] is True
    assert slow["series"]["p95_capped"] == [True]


def test_the_collector_is_stopped_when_the_app_shuts_down(tmp_path, gatewayd_bin, clock) -> None:
    client, _ = make(tmp_path, gatewayd_bin, clock, {"metrics_address": "127.0.0.1:19090", "log_level": "info"},
                     [SAMPLE] * 3)
    stopped = []
    traffic = client.app.state.services.traffic
    real_stop = traffic.stop

    async def spy() -> None:
        stopped.append(True)
        await real_stop()

    traffic.stop = spy
    with client:
        assert not stopped
        client.get("/api/runtime/traffic")
    assert stopped == [True]
