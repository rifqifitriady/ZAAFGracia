from __future__ import annotations

import copy
import json
import stat
import time
from pathlib import Path

from conftest import BASE_URL, EXAMPLE_CONFIG, FAST_HASHER, PORT, sign_in, sign_in_and_change_password

from zaaf_console.history import FILE_NAME, Increase

HOUR = 3600


def make(tmp_path: Path, gatewayd_bin: Path, clock, telemetry: dict | None, answers: list[str] | None = None):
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
        return (answers or [""]).pop(0)

    settings = Settings(config_path=EXAMPLE_CONFIG, base=base, gatewayd=gatewayd_bin, state_dir=tmp_path / "state",
                        port=PORT, static_dir=None)
    app = create_app(settings, hasher=FAST_HASHER, clock=clock, history_fetch=fetch)
    client = TestClient(app, base_url=BASE_URL)
    sign_in_and_change_password(client)
    return client, app.state.services, calls


def seed(services, **hours: dict[str, Increase]) -> int:
    """Writes one covered hour per keyword ('h0' is the current hour, 'h1' the one before, ...)."""
    now_hour = int(time.time()) // HOUR * HOUR
    for name, increases in hours.items():
        services.history.store.add(now_hour - int(name[1:]) * HOUR, increases, 60)
    return now_hour


def test_history_needs_a_session(make_client) -> None:
    assert make_client().get("/api/runtime/traffic/history").status_code == 401


def test_history_needs_the_default_password_changed(make_client) -> None:
    client = make_client()
    assert sign_in(client).status_code == 200
    assert client.get("/api/runtime/traffic/history").status_code == 403


def test_no_history_and_no_telemetry_says_why(tmp_path, gatewayd_bin, clock) -> None:
    client, services, _ = make(tmp_path, gatewayd_bin, clock, None)
    import asyncio

    asyncio.run(services.history.tick())
    assert client.get("/api/runtime/traffic/history").json() == {"available": False, "reason": "telemetry_disabled"}


def test_stored_hours_are_served_with_the_route_list(tmp_path, gatewayd_bin, clock) -> None:
    client, services, _ = make(tmp_path, gatewayd_bin, clock, None)
    now_hour = seed(services, h2={"orders": Increase(10, 1, 2)}, h0={"orders": Increase(5, 0, 0), "site": Increase(3, 0, 0)})
    body = client.get("/api/runtime/traffic/history").json()
    assert body["available"] is True and body["days"] == 35
    assert [h["t_ms"] for h in body["hours"]] == [(now_hour - 2 * HOUR) * 1000, now_hour * 1000]
    assert [h["requests"] for h in body["hours"]] == [10, 8]
    assert body["routes"] == ["orders", "site"]
    assert abs(body["now_ms"] - time.time() * 1000) < 5_000


def test_the_route_filter_narrows_the_hours_and_keeps_the_route_list(tmp_path, gatewayd_bin, clock) -> None:
    client, services, _ = make(tmp_path, gatewayd_bin, clock, None)
    seed(services, h1={"orders": Increase(10, 1, 2)}, h0={"orders": Increase(5, 0, 0), "site": Increase(3, 0, 0)})
    body = client.get("/api/runtime/traffic/history", params={"route": "site"}).json()
    assert [h["requests"] for h in body["hours"]] == [0, 3]
    assert body["routes"] == ["orders", "site"]


def test_hours_older_than_35_days_are_not_served(tmp_path, gatewayd_bin, clock) -> None:
    client, services, _ = make(tmp_path, gatewayd_bin, clock, None)
    now_hour = seed(services, h0={"orders": Increase(1, 0, 0)})
    services.history.store.add(now_hour - 36 * 24 * HOUR, {"old": Increase(9, 0, 0)}, 60)
    body = client.get("/api/runtime/traffic/history").json()
    assert len(body["hours"]) == 1
    assert body["routes"] == ["orders"]


def test_an_empty_or_over_long_route_is_refused(tmp_path, gatewayd_bin, clock) -> None:
    client, _, _ = make(tmp_path, gatewayd_bin, clock, None)
    empty = client.get("/api/runtime/traffic/history", params={"route": ""})
    assert empty.status_code == 400 and empty.json()["code"] == "invalid_route"
    long = client.get("/api/runtime/traffic/history", params={"route": "x" * 129})
    assert long.status_code == 400 and long.json()["code"] == "invalid_route"
    assert client.get("/api/runtime/traffic/history", params={"route": "x" * 128}).status_code == 200


def test_a_history_file_that_cannot_be_used_is_history_unavailable(tmp_path, gatewayd_bin, clock) -> None:
    client, services, _ = make(tmp_path, gatewayd_bin, clock, None)
    (tmp_path / "state" / FILE_NAME).mkdir()  # a directory where the file belongs
    assert client.get("/api/runtime/traffic/history").json() == {"available": False, "reason": "history_unavailable"}


def test_the_recorder_runs_with_the_app_not_with_a_request(tmp_path, gatewayd_bin, clock) -> None:
    from fastapi.testclient import TestClient

    from zaaf_console.app import Settings, create_app

    base = copy.deepcopy(json.loads(EXAMPLE_CONFIG.read_text()))
    base["spec"]["telemetry"] = {"metrics_address": "127.0.0.1:19090", "log_level": "info"}
    calls: list[tuple[str, int]] = []

    async def fetch(host: str, port: int) -> str:
        calls.append((host, port))
        return "# TYPE gatewayd_requests_total counter\n"

    settings = Settings(config_path=EXAMPLE_CONFIG, base=base, gatewayd=gatewayd_bin, state_dir=tmp_path / "state",
                        port=PORT, static_dir=None)
    with TestClient(create_app(settings, hasher=FAST_HASHER, clock=clock, history_fetch=fetch), base_url=BASE_URL):
        # No request is made: the lifespan hook started the recorder. The scrape is answered before its write
        # lands, so wait for the file too; leaving the app first would cancel the write in between.
        for _ in range(500):
            if calls and (tmp_path / "state" / FILE_NAME).exists():
                break
            time.sleep(0.01)
        assert calls == [("127.0.0.1", 19090)]
        assert (tmp_path / "state" / FILE_NAME).exists()


def test_the_covered_seconds_of_an_hour_never_exceed_the_hour(tmp_path, gatewayd_bin, clock) -> None:
    client, services, _ = make(tmp_path, gatewayd_bin, clock, None)
    now_hour = int(time.time()) // HOUR * HOUR
    services.history.store.add(now_hour - HOUR, {"orders": Increase(1, 0, 0)}, 3500)
    services.history.store.add(now_hour - HOUR, {"orders": Increase(1, 0, 0)}, 200)  # the interval that crossed the hour
    services.history.store.add(now_hour, {"orders": Increase(1, 0, 0)}, 60)
    body = client.get("/api/runtime/traffic/history").json()
    assert [h["covered_s"] for h in body["hours"]] == [HOUR, 60]


def test_a_route_is_only_ever_a_parameter(tmp_path, gatewayd_bin, clock) -> None:
    client, services, _ = make(tmp_path, gatewayd_bin, clock, None)
    seed(services, h0={"orders": Increase(5, 0, 0)})
    for hostile in ("x'; DROP TABLE hourly; --", "' OR '1'='1", "orders' --", "%", "_", "a\x00b"):
        response = client.get("/api/runtime/traffic/history", params={"route": hostile})
        assert response.status_code == 200
        assert [h["requests"] for h in response.json()["hours"]] == [0]  # no route of that name: a covered hour at zero
    body = client.get("/api/runtime/traffic/history").json()
    assert [h["requests"] for h in body["hours"]] == [5] and body["routes"] == ["orders"]


def test_the_history_file_is_private_and_lives_in_the_state_dir(tmp_path, gatewayd_bin, clock) -> None:
    client, services, _ = make(tmp_path, gatewayd_bin, clock, None)
    seed(services, h0={"orders": Increase(5, 0, 0)})
    path = tmp_path / "state" / FILE_NAME
    assert path.is_file() and stat.S_IMODE(path.stat().st_mode) == 0o600


def test_the_recorder_stops_with_the_app_and_leaves_no_task(tmp_path, gatewayd_bin, clock) -> None:
    from fastapi.testclient import TestClient

    from zaaf_console.app import Settings, create_app

    base = copy.deepcopy(json.loads(EXAMPLE_CONFIG.read_text()))
    base["spec"]["telemetry"] = {"metrics_address": "127.0.0.1:19090", "log_level": "info"}

    async def fetch(host: str, port: int) -> str:
        return "# TYPE gatewayd_requests_total counter\n"

    settings = Settings(config_path=EXAMPLE_CONFIG, base=base, gatewayd=gatewayd_bin, state_dir=tmp_path / "state",
                        port=PORT, static_dir=None)
    app = create_app(settings, hasher=FAST_HASHER, clock=clock, history_fetch=fetch)
    recorder = app.state.services.history
    with TestClient(app, base_url=BASE_URL):
        assert recorder._task is not None and not recorder._task.done()
        task = recorder._task
    assert recorder._task is None and task.done()


def test_a_client_that_never_enters_the_app_starts_no_recorder(tmp_path, gatewayd_bin, clock) -> None:
    _, services, _ = make(tmp_path, gatewayd_bin, clock, None)
    assert services.history._task is None
