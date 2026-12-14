from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest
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


# --- apply mode: the address of the configuration gatewayd runs (U3c final review I4) ---------------------


class ApplyTraffic:
    """An apply-mode console on a fake gatewayd admin socket, with a recording metrics fetch."""

    def __init__(self, tmp_path: Path, gatewayd_bin: Path, clock, fake) -> None:
        from fake_admin import FakeGateway

        from zaaf_console.apply_file import serialise

        managed = tmp_path / "managed"
        managed.mkdir()
        self.live = managed / "gateway.json"
        document = json.loads(EXAMPLE_CONFIG.read_text())
        document["spec"]["telemetry"] = {"metrics_address": "127.0.0.1:19090", "log_level": "info"}
        self.live.write_bytes(serialise(document))
        self.tmp_path, self.gatewayd_bin, self.clock, self.fake = tmp_path, gatewayd_bin, clock, fake
        self.gateway = FakeGateway(fake, self.live)
        self.calls: list[tuple[str, int]] = []
        self.answers: list[str] = []
        self.client = self.start()
        sign_in_and_change_password(self.client)

    def start(self):
        from fastapi.testclient import TestClient

        from zaaf_console.app import Settings, create_app
        from zaaf_console.drafts import load_base

        async def fetch(host: str, port: int) -> str:
            self.calls.append((host, port))
            return self.answers.pop(0)

        settings = Settings(config_path=self.live, base=load_base(self.live), gatewayd=self.gatewayd_bin,
                            state_dir=self.tmp_path / "state", port=PORT, static_dir=None,
                            admin_socket=self.fake.path)
        app = create_app(settings, hasher=FAST_HASHER, clock=self.clock, traffic_fetch=fetch)
        return TestClient(app, base_url=BASE_URL)

    def traffic(self) -> dict:
        self.client.app.state.services.apply.runtime.invalidate()  # as if the 2 s status cache had expired
        return self.client.get("/api/runtime/traffic").json()

    def tick(self) -> None:
        asyncio.run(self.client.app.state.services.traffic.scrape_once())  # the poller's next tick

    def apply_new_metrics_port(self, port: int) -> dict:
        import uuid

        from conftest import CSRF

        current = self.client.get("/api/console/draft").json()
        document = copy.deepcopy(current["draft"])
        document["spec"]["telemetry"]["metrics_address"] = f"127.0.0.1:{port}"
        saved = self.client.put("/api/console/draft", content=json.dumps(document),
                                headers={**CSRF, "If-Match": f'"{current["version"]}"'})
        version = saved.json()["version"]
        response = self.client.post(
            "/api/console/apply",
            json={"operation_id": str(uuid.uuid4()), "draft_version": version, "acknowledge": "restart_pending"},
            headers={**CSRF, "If-Match": f'"{version}"'},
        )
        assert response.status_code == 200, response.text
        return response.json()

    def restart_gatewayd(self) -> None:
        import hashlib

        self.gateway.active_sha = hashlib.sha256(self.live.read_bytes()).hexdigest()
        self.gateway.generation = 1

    def close(self) -> None:
        self.client.app.state.services.apply.applier.close()


@pytest.fixture
def apply_traffic(tmp_path: Path, gatewayd_bin: Path, clock):
    from fake_admin import ThreadedFakeAdmin, cleanup, short_socket_dir

    sockdir = short_socket_dir()
    with ThreadedFakeAdmin(sockdir / "admin.sock") as fake:
        environment = ApplyTraffic(tmp_path, gatewayd_bin, clock, fake)
        try:
            yield environment
        finally:
            environment.close()
    cleanup(sockdir)


def collecting(env: ApplyTraffic) -> None:
    """Two real scrapes on the running address: the answer has numbers."""
    env.answers += [scaled(1), scaled(2)]
    assert env.traffic() == {"available": False, "reason": "warming_up"}
    env.tick()
    assert env.traffic()["available"] is True


def test_restart_pending_apply_keeps_reading_the_running_address(apply_traffic) -> None:
    env = apply_traffic
    collecting(env)
    assert env.apply_new_metrics_port(19191)["state"] == "restart_pending"
    # The diff base moved to the written file; gatewayd still runs the old one and listens on the old port.
    base = env.client.app.state.services.base.get()
    assert base["spec"]["telemetry"]["metrics_address"] == "127.0.0.1:19191"
    env.answers.append(scaled(3))
    env.tick()
    body = env.traffic()
    assert body["available"] is True and body["to_ms"] > body["from_ms"]  # the buffer was kept
    assert set(env.calls) == {("127.0.0.1", 19090)}


def test_after_the_restart_the_new_address_is_read(apply_traffic) -> None:
    env = apply_traffic
    collecting(env)
    env.apply_new_metrics_port(19191)
    env.restart_gatewayd()  # the status answer now names the written file
    env.answers.append(scaled(1))
    assert env.traffic() == {"available": False, "reason": "warming_up"}  # a new endpoint starts over
    assert env.calls[-1] == ("127.0.0.1", 19191)


def test_a_new_console_finds_the_running_revision_in_history(apply_traffic) -> None:
    env = apply_traffic
    collecting(env)
    env.apply_new_metrics_port(19191)
    env.close()
    env.client = env.start()  # the live file now holds the written file; gatewayd still runs revision 0
    env.answers.append(scaled(1))
    from conftest import CSRF, NEW_PASSWORD

    assert env.client.post("/api/auth/login", json={"username": "admin", "password": NEW_PASSWORD},
                           headers=CSRF).status_code == 200
    assert env.traffic() == {"available": False, "reason": "warming_up"}
    assert env.calls[-1] == ("127.0.0.1", 19090)


def test_an_unknown_running_config_is_said_not_guessed(apply_traffic) -> None:
    env = apply_traffic
    collecting(env)
    calls = len(env.calls)
    env.gateway.active_sha = "0" * 64  # gatewayd restarted on bytes the console never had
    assert env.traffic() == {"available": False, "reason": "running_config_unknown"}
    env.tick()  # the poller does not dial a guessed address either
    assert len(env.calls) == calls
    assert env.traffic() == {"available": False, "reason": "running_config_unknown"}


def test_an_unreachable_gateway_is_said_not_guessed(apply_traffic) -> None:
    from fake_admin import Reply

    env = apply_traffic
    collecting(env)
    calls = len(env.calls)
    env.fake.routes[("GET", "/v1/status")] = Reply(close_without_answer=True)
    env.fake.routes[("GET", "/health/ready")] = Reply(close_without_answer=True)
    assert env.traffic() == {"available": False, "reason": "gateway_unreachable"}
    assert len(env.calls) == calls


def test_the_running_address_comes_back_with_its_buffer(apply_traffic) -> None:
    env = apply_traffic
    collecting(env)
    known = env.gateway.active_sha
    env.gateway.active_sha = "0" * 64
    assert env.traffic()["reason"] == "running_config_unknown"
    env.gateway.active_sha = known  # the same address again: the same counters, so the buffer is kept
    env.answers.append(scaled(3))
    env.tick()
    assert env.traffic()["available"] is True


def test_u2_mode_reads_the_config_file_and_asks_no_gateway(tmp_path, gatewayd_bin, clock) -> None:
    client, calls = make(tmp_path, gatewayd_bin, clock, {"metrics_address": "127.0.0.1:19090", "log_level": "info"},
                         [scaled(1)])
    assert client.app.state.services.apply is None
    assert client.get("/api/runtime/traffic").json() == {"available": False, "reason": "warming_up"}
    assert calls == [("127.0.0.1", 19090)]


def test_a_spec_that_is_not_an_object_reads_as_no_telemetry(tmp_path, gatewayd_bin, clock) -> None:
    from fastapi.testclient import TestClient

    from zaaf_console.app import Settings, create_app

    settings = Settings(config_path=EXAMPLE_CONFIG, base={"spec": []}, gatewayd=gatewayd_bin,
                        state_dir=tmp_path / "state", port=PORT, static_dir=None)
    client = TestClient(create_app(settings, hasher=FAST_HASHER, clock=clock), base_url=BASE_URL)
    sign_in_and_change_password(client)
    assert client.get("/api/runtime/traffic").json() == {"available": False, "reason": "telemetry_disabled"}
