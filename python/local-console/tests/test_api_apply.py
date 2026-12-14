from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import threading
import uuid
from pathlib import Path

import pytest
from conftest import BASE_URL, CSRF, EXAMPLE_CONFIG, FAST_HASHER, NEW_PASSWORD, PORT, sign_in_and_change_password
from fake_admin import FakeGateway, Reply, ThreadedFakeAdmin, cleanup, short_socket_dir

from zaaf_console.apply_file import read_applied, serialise, sha256_hex
from zaaf_console.audit import AuditLog

EXAMPLE = json.loads(EXAMPLE_CONFIG.read_text())


def op_id() -> str:
    return str(uuid.uuid4())


def build_client(live: Path, state: Path, gatewayd_bin: Path, clock, socket: Path, runner=None):
    from fastapi.testclient import TestClient

    from zaaf_console.app import Settings, create_app
    from zaaf_console.drafts import load_base

    settings = Settings(
        config_path=live, base=load_base(live), gatewayd=gatewayd_bin, state_dir=state,
        port=PORT, static_dir=None, admin_socket=socket,
    )
    return TestClient(create_app(settings, hasher=FAST_HASHER, clock=clock, gatewayd=runner), base_url=BASE_URL)


class ApplyEnv:
    """An apply-mode console: live file in a managed dir, a fake gatewayd admin socket, signed in."""

    def __init__(self, tmp_path: Path, gatewayd_bin: Path, clock, fake, sockdir: Path) -> None:
        self.tmp_path, self.gatewayd_bin, self.clock, self.sockdir = tmp_path, gatewayd_bin, clock, sockdir
        managed = tmp_path / "managed"
        managed.mkdir()
        self.live = managed / "gateway.json"
        self.live.write_bytes(serialise(EXAMPLE))
        self.state = tmp_path / "state"
        self.runner = None  # a GatewaydRunner stand-in for the next start()
        self.gateway = FakeGateway(fake, self.live)
        self.client = self.start()
        sign_in_and_change_password(self.client)

    def start(self):
        return build_client(self.live, self.state, self.gatewayd_bin, self.clock, self.sockdir / "admin.sock", self.runner)

    def restart(self):
        """Stops this console (releasing apply.lock) and starts a new one on the same state dir, signed in."""
        self.client.app.state.services.apply.applier.close()
        self.client = self.start()
        response = self.client.post(
            "/api/auth/login", json={"username": "admin", "password": NEW_PASSWORD}, headers=CSRF
        )
        assert response.status_code == 200
        return self.client


@pytest.fixture
def env(tmp_path: Path, gatewayd_bin: Path, clock):
    sockdir = short_socket_dir()
    with ThreadedFakeAdmin(sockdir / "admin.sock") as fake:
        environment = ApplyEnv(tmp_path, gatewayd_bin, clock, fake, sockdir)
        try:
            yield environment
        finally:
            environment.client.app.state.services.apply.applier.close()
    cleanup(sockdir)


@pytest.fixture
def apply_env(env):
    return env.client, env.gateway, env.live, env.clock


def edit_draft(client, mutate) -> int:
    current = client.get("/api/console/draft").json()
    document = copy.deepcopy(current["draft"])
    mutate(document)
    response = client.put(
        "/api/console/draft", content=json.dumps(document), headers={**CSRF, "If-Match": f'"{current["version"]}"'}
    )
    assert response.status_code == 200
    return response.json()["version"]


def rename_first_route(document: dict) -> None:
    document["spec"]["routes"][0]["id"] = "renamed-route"


def move_listener(document: dict) -> None:
    document["spec"]["listeners"][0]["address"] = "127.0.0.1:18099"


def post_apply(client, version: int, *, operation_id: str | None = None, if_match: str | None = None, **body):
    return client.post(
        "/api/console/apply",
        json={"operation_id": operation_id or op_id(), "draft_version": version, **body},
        headers={**CSRF, "If-Match": if_match if if_match is not None else f'"{version}"'},
    )


def post_rollback(client, history_id: str, seq: int, *, operation_id: str | None = None, **body):
    return client.post(
        "/api/console/rollback",
        json={"operation_id": operation_id or op_id(), "history_id": history_id, **body},
        headers={**CSRF, "If-Match": f'"{seq}"'},
    )


def post_adopt(client, seq: int, *, operation_id: str | None = None):
    return client.post(
        "/api/console/adopt-live", json={"operation_id": operation_id or op_id()}, headers={**CSRF, "If-Match": f'"{seq}"'}
    )


def edit_live_by_hand(live: Path, gateway: FakeGateway, route_id: str = "edited-by-hand") -> None:
    edited = json.loads(live.read_bytes())
    edited["spec"]["routes"][0]["id"] = route_id
    live.write_bytes(serialise(edited))
    gateway.active_sha = hashlib.sha256(live.read_bytes()).hexdigest()  # operator reloaded by hand


# --- the brief's tests (codes per U3-api-contract §4) ---------------------------------------------


def test_context_and_runtime_report_apply_enabled(apply_env) -> None:
    client, gateway, live, _ = apply_env
    context = client.get("/api/console/context").json()
    assert context["runtime_connected"] is True
    assert context["capabilities"]["apply"] == {"enabled": True, "reason": None}
    runtime = client.get("/api/console/runtime").json()
    assert runtime["runtime"]["status"]["generation"] == 1
    assert runtime["runtime"]["flags"]["in_sync"] is True


def test_apply_writes_reloads_and_updates_the_base(apply_env) -> None:
    client, gateway, live, _ = apply_env
    version = edit_draft(client, rename_first_route)
    result = post_apply(client, version).json()
    assert result["state"] == "active" and result["generation"]["after"] == 2
    assert json.loads(live.read_bytes())["spec"]["routes"][0]["id"] == "renamed-route"
    draft = client.get("/api/console/draft").json()
    assert draft["base"] == draft["draft"]  # nothing left to apply
    assert client.get("/api/console/history").json()["applied_seq"] == 1


def test_apply_needs_if_match_matching_the_draft(apply_env) -> None:
    client, *_ = apply_env
    version = edit_draft(client, rename_first_route)
    missing = client.post("/api/console/apply", json={"operation_id": op_id(), "draft_version": version}, headers=CSRF)
    assert missing.status_code == 428
    stale = post_apply(client, version - 1)
    assert stale.status_code == 412 and stale.json()["code"] == "version_conflict"
    assert stale.json()["current_version"] == version


def test_rejected_reload_is_200_with_state_rejected(apply_env) -> None:
    client, gateway, live, _ = apply_env
    gateway.reload_replies = [Reply(422, {"code": "CONFIG_INVALID", "errors": [{"code": "TLS_UNAVAILABLE", "pointer": "/spec/listeners/0/tls", "message": "m"}]})]
    before = live.read_bytes()
    result = post_apply(client, edit_draft(client, rename_first_route))
    assert result.status_code == 200 and result.json()["state"] == "rejected" and result.json()["file_reverted"]
    assert result.json()["code"] == "CONFIG_INVALID"
    assert live.read_bytes() == before


def test_invalid_draft_is_refused_with_pointers(apply_env) -> None:
    client, *_ = apply_env

    def break_path(document: dict) -> None:
        document["spec"]["routes"][0]["matches"][0]["path"]["value"] = "/api?x"

    response = post_apply(client, edit_draft(client, break_path))
    assert response.status_code == 422 and response.json()["code"] == "CONFIG_INVALID"
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["errors"][0]["pointer"].startswith("/spec/routes/0")


def test_reauth_after_ten_minutes_is_403_and_keeps_the_session(apply_env) -> None:
    client, gateway, live, clock = apply_env
    clock.advance(11 * 60)
    version = edit_draft(client, rename_first_route)
    assert post_apply(client, version).json()["code"] == "reauth_required"
    wrong = post_apply(client, version, password="not it")
    assert wrong.status_code == 403 and wrong.json()["code"] == "reauth_failed"
    assert client.get("/api/console/context").status_code == 200  # session still valid
    ok = post_apply(client, version, password=NEW_PASSWORD)
    assert ok.status_code == 200 and ok.json()["state"] == "active"
    again = post_apply(client, edit_draft(client, lambda d: d["spec"]["routes"][0].update(id="third")))
    assert again.status_code == 200  # within the new 10-minute window


def test_restart_required_then_acknowledged(apply_env) -> None:
    client, gateway, *_ = apply_env
    version = edit_draft(client, move_listener)
    diff = client.get("/api/console/diff").json()
    assert [p["pointer"] for p in diff["restart_required"]] == ["/spec/listeners/0/address"]
    blocked = post_apply(client, version)
    assert blocked.status_code == 409 and blocked.json()["code"] == "RESTART_REQUIRED"
    assert [p["pointer"] for p in blocked.json()["errors"]] == ["/spec/listeners/0/address"]
    written = post_apply(client, version, acknowledge="restart_pending").json()
    assert written["state"] == "restart_pending" and gateway.generation == 1
    runtime = client.get("/api/console/runtime").json()
    assert runtime["apply"] == {"enabled": False, "reason": "restart_pending"}
    assert runtime["runtime"]["flags"]["restart_pending"] is True


def test_rollback_restores_a_previous_revision(apply_env) -> None:
    client, gateway, live, _ = apply_env
    original = live.read_bytes()
    post_apply(client, edit_draft(client, rename_first_route))
    history = client.get("/api/console/history").json()
    previous = next(e for e in history["entries"] if not e["current"])
    response = post_rollback(client, previous["history_id"], history["applied_seq"])
    assert response.status_code == 200 and response.json()["state"] == "active"
    assert response.json()["kind"] == "rollback"
    assert live.read_bytes() == original and gateway.generation == 3  # a new generation, never a downgrade
    assert client.get("/api/console/draft").json()["base"] == EXAMPLE
    twice = post_rollback(client, previous["history_id"], history["applied_seq"])
    assert twice.status_code == 412 and twice.json()["code"] == "version_conflict"


def test_outside_edit_disables_apply_until_adopted(apply_env) -> None:
    client, gateway, live, _ = apply_env
    edit_live_by_hand(live, gateway)
    client.app.state.services.apply.runtime.invalidate()
    assert client.get("/api/console/runtime").json()["apply"] == {"enabled": False, "reason": "live_config_drift"}
    first = post_apply(client, edit_draft(client, rename_first_route))
    assert first.status_code == 409 and first.json()["code"] == "live_config_drift"
    assert first.json()["errors"] == []
    adopt = post_adopt(client, 0)
    assert adopt.status_code == 200
    assert set(adopt.json()) >= {"operation_id", "sha256", "audit_id"}
    assert adopt.json()["sha256"] == sha256_hex(live.read_bytes())
    assert client.get("/api/console/draft").json()["base"]["spec"]["routes"][0]["id"] == "edited-by-hand"
    assert client.get("/api/console/runtime").json()["apply"]["enabled"] is True


def test_gateway_down_refuses_and_writes_nothing(tmp_path: Path, gatewayd_bin: Path, clock) -> None:
    sockdir = short_socket_dir()
    live = tmp_path / "gateway.json"
    live.write_bytes(serialise(EXAMPLE))
    client = build_client(live, tmp_path / "state", gatewayd_bin, clock, sockdir / "absent.sock")
    try:
        sign_in_and_change_password(client)
        assert client.get("/api/console/runtime").json()["apply"] == {"enabled": False, "reason": "gateway_unreachable"}
        context = client.get("/api/console/context").json()
        assert context["runtime_connected"] is False
        assert context["capabilities"]["apply"] == {"enabled": False, "reason": "gateway_unreachable"}
        response = post_apply(client, edit_draft(client, rename_first_route))
        assert response.status_code == 503 and response.json()["code"] == "gateway_unreachable"
        assert live.read_bytes() == serialise(EXAMPLE)
    finally:
        client.app.state.services.apply.applier.close()
        cleanup(sockdir)


def test_activity_lists_outcomes_without_config_values(apply_env) -> None:
    client, *_ = apply_env
    post_apply(client, edit_draft(client, rename_first_route))
    records = client.get("/api/console/activity").json()["records"]
    assert records[0]["kind"] == "apply" and records[0]["state"] == "active"
    assert "renamed-route" not in json.dumps(records)


def test_apply_endpoints_need_apply_mode(make_client) -> None:
    client = make_client()
    sign_in_and_change_password(client)
    response = client.post("/api/console/apply", json={"operation_id": op_id(), "draft_version": 1}, headers={**CSRF, "If-Match": '"1"'})
    assert response.status_code == 409 and response.json()["code"] == "apply_not_configured"
    assert client.get("/api/console/runtime").json() == {"apply": {"enabled": False, "reason": "not_configured"}, "runtime": None}


# --- U2 behaviour without --admin-socket -----------------------------------------------------------


def test_without_admin_socket_every_apply_endpoint_is_not_configured(make_client) -> None:
    client = make_client()
    sign_in_and_change_password(client)
    uid = op_id()
    calls = [
        client.post("/api/console/rollback", json={"operation_id": uid, "history_id": "0000000000001-aaaaaaaaaaaa"},
                    headers={**CSRF, "If-Match": '"0"'}),
        client.post("/api/console/adopt-live", json={"operation_id": uid}, headers={**CSRF, "If-Match": '"0"'}),
        client.get(f"/api/console/apply/{uid}"),
        client.get("/api/console/history"),
        client.get("/api/console/activity"),
    ]
    assert [(r.status_code, r.json()["code"]) for r in calls] == [(409, "apply_not_configured")] * 5
    assert "restart_required" not in client.get("/api/console/diff").json()


def test_apply_endpoints_need_a_session(make_client) -> None:
    client = make_client()
    assert client.get("/api/console/runtime").status_code == 401
    assert client.post("/api/console/apply", json={}, headers=CSRF).status_code == 401
    assert client.get("/api/console/history").status_code == 401


# --- contract §1: idempotent replay is checked first ---------------------------------------------


def test_replay_runs_before_if_match_reauth_and_the_lock(apply_env) -> None:
    client, gateway, live, clock = apply_env
    version = edit_draft(client, rename_first_route)
    uid = op_id()
    first = post_apply(client, version, operation_id=uid)
    assert first.status_code == 200
    clock.advance(11 * 60)  # re-auth is due now
    edit_draft(client, lambda d: d["spec"]["routes"][0].update(id="later"))  # the draft moved on
    replay = post_apply(client, version, operation_id=uid, if_match='"1"')
    assert replay.status_code == 200 and replay.json() == first.json()
    no_if_match = client.post("/api/console/apply", json={"operation_id": uid, "draft_version": version}, headers=CSRF)
    assert no_if_match.status_code == 200 and no_if_match.json() == first.json()
    assert gateway.generation == 2  # applied once
    # A replay has no side effects: the base stays what was applied, not the newer draft.
    assert client.get("/api/console/draft").json()["base"]["spec"]["routes"][0]["id"] == "renamed-route"


def test_a_refused_request_is_not_stored_and_is_evaluated_again(apply_env) -> None:
    client, gateway, live, _ = apply_env
    gateway.ready = False
    version = edit_draft(client, rename_first_route)
    uid = op_id()
    refused = post_apply(client, version, operation_id=uid)
    assert refused.status_code == 503 and refused.json()["code"] == "gateway_not_ready"
    gateway.ready = True
    retried = post_apply(client, version, operation_id=uid)
    assert retried.status_code == 200 and retried.json()["state"] == "active"


def test_rollback_and_adopt_replay_their_stored_outcomes(apply_env) -> None:
    client, gateway, live, _ = apply_env
    post_apply(client, edit_draft(client, rename_first_route))
    history = client.get("/api/console/history").json()
    previous = next(e for e in history["entries"] if not e["current"])
    uid = op_id()
    first = post_rollback(client, previous["history_id"], history["applied_seq"], operation_id=uid)
    again = post_rollback(client, previous["history_id"], 0, operation_id=uid)  # stale If-Match: still a replay
    assert again.status_code == 200 and again.json() == first.json()
    edit_live_by_hand(live, gateway)
    seq = client.get("/api/console/history").json()["applied_seq"]
    adopt_id = op_id()
    adopted = post_adopt(client, seq, operation_id=adopt_id)
    replay = post_adopt(client, 0, operation_id=adopt_id)
    assert replay.status_code == 200 and replay.json() == adopted.json()


def test_replay_survives_a_console_restart(env) -> None:
    client = env.client
    version = edit_draft(client, rename_first_route)
    apply_id = op_id()
    applied = post_apply(client, version, operation_id=apply_id).json()
    edit_live_by_hand(env.live, env.gateway)
    adopt_id = op_id()
    adopted = post_adopt(client, 1, operation_id=adopt_id).json()
    generation = env.gateway.generation

    client = env.restart()
    replay = post_apply(client, version, operation_id=apply_id, if_match='"999"')
    assert replay.status_code == 200
    body = replay.json()
    assert (body["operation_id"], body["kind"], body["state"], body["sha256"]) == (
        apply_id, "apply", "active", applied["sha256"],
    )
    assert body["generation"] == applied["generation"] and body["audit_id"] == applied["audit_id"]
    assert env.gateway.generation == generation  # never applied twice
    adopt_replay = post_adopt(client, 0, operation_id=adopt_id)
    assert adopt_replay.status_code == 200
    assert {k: adopt_replay.json()[k] for k in ("operation_id", "sha256", "audit_id")} == {
        k: adopted[k] for k in ("operation_id", "sha256", "audit_id")
    }
    assert client.get(f"/api/console/apply/{adopt_id}").json()["sha256"] == adopted["sha256"]


# --- contract §2: GET /apply/{operation_id} ---------------------------------------------------------


def test_get_apply_answers_stored_in_flight_and_unknown(apply_env) -> None:
    client, *_ = apply_env
    uid = op_id()
    result = post_apply(client, edit_draft(client, rename_first_route), operation_id=uid).json()
    stored = client.get(f"/api/console/apply/{uid}")
    assert stored.status_code == 200 and stored.json() == result
    unknown = client.get(f"/api/console/apply/{op_id()}")
    assert unknown.status_code == 404 and unknown.json()["code"] == "operation_unknown"
    malformed = client.get("/api/console/apply/NOT-A-UUID")
    assert malformed.status_code == 404 and malformed.json()["code"] == "operation_unknown"
    running = op_id()
    applier = client.app.state.services.apply.applier
    applier._running = running  # what `in_flight` reports while the operation holds the lock
    try:
        busy = client.get(f"/api/console/apply/{running}")
        assert busy.status_code == 409 and busy.json()["code"] == "apply_in_progress"
        same = post_apply(client, 1, operation_id=running)
        assert same.status_code == 409 and same.json()["code"] == "apply_in_progress"
    finally:
        applier._running = None


# --- contract §3: re-auth throttle ------------------------------------------------------------------


def test_locked_reauth_throttle_is_429_login_locked_and_keeps_the_session(apply_env) -> None:
    client, gateway, live, clock = apply_env
    clock.advance(11 * 60)
    version = edit_draft(client, rename_first_route)
    codes = [post_apply(client, version, password="wrong").json()["code"] for _ in range(5)]
    assert codes == ["reauth_failed"] * 5
    locked = post_apply(client, version, password=NEW_PASSWORD)
    assert locked.status_code == 429 and locked.json()["code"] == "login_locked"
    assert int(locked.headers["retry-after"]) > 0
    assert client.get("/api/console/context").status_code == 200
    assert live.read_bytes() == serialise(EXAMPLE)
    clock.advance(31)
    assert post_apply(client, version, password=NEW_PASSWORD).json()["state"] == "active"
    kinds = [r["kind"] for r in client.get("/api/console/activity?kind=reauth_failed").json()["records"]]
    assert kinds == ["reauth_failed"] * 5


def test_rollback_needs_reauth_too(apply_env) -> None:
    client, gateway, live, clock = apply_env
    post_apply(client, edit_draft(client, rename_first_route))
    history = client.get("/api/console/history").json()
    previous = next(e for e in history["entries"] if not e["current"])
    clock.advance(11 * 60)
    response = post_rollback(client, previous["history_id"], history["applied_seq"])
    assert response.status_code == 403 and response.json()["code"] == "reauth_required"
    ok = post_rollback(client, previous["history_id"], history["applied_seq"], password=NEW_PASSWORD)
    assert ok.status_code == 200 and ok.json()["state"] == "active"


# --- request bodies and preconditions --------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"operation_id": "6F9619FF-8B86-D011-B42D-00C04FC964FF", "draft_version": 2},  # not lowercase
        {"operation_id": "not-a-uuid", "draft_version": 2},
        {"operation_id": "6f9619ff-8b86-d011-b42d-00c04fc964ff", "draft_version": 2, "extra": 1},
        {"operation_id": "6f9619ff-8b86-d011-b42d-00c04fc964ff", "draft_version": 2, "acknowledge": "yes"},
        {"operation_id": "6f9619ff-8b86-d011-b42d-00c04fc964ff"},
    ],
)
def test_apply_bodies_are_strict(apply_env, body) -> None:
    client, *_ = apply_env
    response = client.post("/api/console/apply", json=body, headers={**CSRF, "If-Match": '"2"'})
    assert response.status_code == 400 and response.json()["code"] == "invalid_request"


def test_apply_body_over_4_kib_is_refused(apply_env) -> None:
    client, *_ = apply_env
    body = {"operation_id": op_id(), "draft_version": 1, "password": "x" * 1000}
    padded = json.dumps(body) + " " * 4096
    response = client.post("/api/console/apply", content=padded, headers={**CSRF, "If-Match": '"1"'})
    assert response.status_code == 413 and response.json()["code"] == "request_too_large"


def test_null_password_and_acknowledge_are_accepted_as_absent(apply_env) -> None:
    client, *_ = apply_env
    version = edit_draft(client, rename_first_route)
    response = post_apply(client, version, password=None, acknowledge=None)
    assert response.status_code == 200 and response.json()["state"] == "active"


def test_rollback_preconditions(apply_env) -> None:
    client, *_ = apply_env
    missing = client.post(
        "/api/console/rollback", json={"operation_id": op_id(), "history_id": "0000000000001-aaaaaaaaaaaa"}, headers=CSRF
    )
    assert missing.status_code == 428 and missing.json()["code"] == "precondition_required"
    unknown = post_rollback(client, "0000000000001-aaaaaaaaaaaa", 0)
    assert unknown.status_code == 404 and unknown.json()["code"] == "history_not_found"
    stale = post_rollback(client, "0000000000001-aaaaaaaaaaaa", 5)
    assert stale.status_code == 412 and stale.json()["code"] == "version_conflict"
    assert stale.json()["applied_seq"] == 0


def test_adopt_preconditions(apply_env) -> None:
    client, gateway, live, _ = apply_env
    missing = client.post("/api/console/adopt-live", json={"operation_id": op_id()}, headers=CSRF)
    assert missing.status_code == 428
    stale = post_adopt(client, 3)
    assert stale.status_code == 412 and stale.json()["code"] == "version_conflict"
    extra = client.post(
        "/api/console/adopt-live", json={"operation_id": op_id(), "password": "x"}, headers={**CSRF, "If-Match": '"0"'}
    )
    assert extra.status_code == 400
    live.write_bytes(b"[]\n")
    invalid = post_adopt(client, 0)
    assert invalid.status_code == 422 and invalid.json()["code"] == "live_file_invalid"


def test_refusals_carry_no_paths(apply_env) -> None:
    client, gateway, live, _ = apply_env
    edit_live_by_hand(live, gateway)
    response = post_apply(client, edit_draft(client, rename_first_route))
    assert str(live.parent) not in response.text and "gateway.json" not in response.text


def test_refusals_after_auth_are_audited_as_apply_refused(apply_env) -> None:
    client, gateway, live, _ = apply_env
    gateway.ready = False
    uid = op_id()
    post_apply(client, edit_draft(client, rename_first_route), operation_id=uid)
    records = client.get("/api/console/activity?kind=apply_refused").json()["records"]
    assert [(r["operation_id"], r["code"]) for r in records] == [(uid, "gateway_not_ready")]
    assert client.get(f"/api/console/apply/{uid}").status_code == 404  # a refusal is never a stored outcome


# --- runtime view, history, activity ----------------------------------------------------------------


def test_runtime_snapshot_shape(apply_env) -> None:
    client, gateway, live, _ = apply_env
    runtime = client.get("/api/console/runtime").json()["runtime"]
    assert set(runtime) == {
        "reachable", "reason", "ready", "reasons", "status", "live_sha256", "applied", "flags", "restarted",
    }
    assert set(runtime["status"]) == {
        "version", "generation", "config_sha256", "activated_at_ms", "ready", "shutting_down",
        "listeners", "retained_generations", "last_reload", "capabilities",
    }
    assert runtime["live_sha256"] == sha256_hex(live.read_bytes())
    assert runtime["applied"]["seq"] == 0 and runtime["applied"]["status"] == "ok"
    assert runtime["flags"] == {
        "drift": False, "file_ahead_of_runtime": False, "restart_pending": False, "inconsistent": False, "in_sync": True,
        "apply_in_progress": False,  # Task 5 review I2
    }


def test_gateway_not_ready_disables_apply(apply_env) -> None:
    client, gateway, *_ = apply_env
    gateway.ready = False
    runtime = client.get("/api/console/runtime").json()
    assert runtime["apply"] == {"enabled": False, "reason": "gateway_not_ready"}
    assert runtime["runtime"]["reasons"] == ["listeners_not_accepting"]
    assert client.get("/api/console/context").json()["runtime_connected"] is False


def test_runtime_reports_a_file_ahead_of_the_runtime(apply_env) -> None:
    client, gateway, live, _ = apply_env
    gateway.active_sha = "f" * 64
    runtime = client.get("/api/console/runtime").json()
    assert runtime["apply"] == {"enabled": False, "reason": "live_file_mismatch"}
    assert runtime["runtime"]["flags"]["file_ahead_of_runtime"] is True


def test_history_lists_revisions_newest_first(apply_env) -> None:
    client, *_ = apply_env
    post_apply(client, edit_draft(client, rename_first_route))
    history = client.get("/api/console/history").json()
    assert history["applied_seq"] == 1
    assert [e["current"] for e in history["entries"]] == [True, False]
    assert set(history["entries"][0]) == {"history_id", "sha256", "saved_at_ms", "current"}
    ids = [e["history_id"] for e in history["entries"]]
    assert ids == sorted(ids, reverse=True)


def test_activity_filters_and_pages(apply_env) -> None:
    client, gateway, *_ = apply_env
    post_apply(client, edit_draft(client, rename_first_route))
    gateway.reload_replies = [Reply(422, {"code": "CONFIG_INVALID", "errors": []})]
    post_apply(client, edit_draft(client, lambda d: d["spec"]["routes"][0].update(id="third")))
    records = client.get("/api/console/activity").json()["records"]
    assert [r["state"] for r in records] == ["rejected", "active"]
    assert all(r["phase"] == "finished" for r in records)
    rejected = client.get("/api/console/activity?state=rejected").json()["records"]
    assert [r["state"] for r in rejected] == ["rejected"]
    older = client.get(f"/api/console/activity?before={records[0]['seq']}&limit=1").json()["records"]
    assert [r["seq"] for r in older] == [records[1]["seq"]]
    assert client.get("/api/console/activity?limit=0").status_code == 400
    assert client.get("/api/console/activity?limit=201").status_code == 400
    assert client.get("/api/console/activity?before=x").status_code == 400


def test_diff_reports_restart_required_only_for_restart_fields(apply_env) -> None:
    client, *_ = apply_env
    edit_draft(client, rename_first_route)
    assert client.get("/api/console/diff").json()["restart_required"] == []


# --- startup: baseline, base, lock and reconcile ----------------------------------------------------


def test_first_start_records_the_live_file_as_revision_0(env) -> None:
    applied = read_applied(env.state)
    assert applied.seq == 0 and applied.sha256 == sha256_hex(env.live.read_bytes()) and applied.status == "ok"
    entries = env.client.get("/api/console/history").json()["entries"]
    assert [(e["history_id"], e["current"]) for e in entries] == [(applied.history_id, True)]


def test_the_base_after_a_restart_is_the_applied_revision(env) -> None:
    post_apply(env.client, edit_draft(env.client, rename_first_route))
    client = env.restart()
    draft = client.get("/api/console/draft").json()
    assert draft["base"]["spec"]["routes"][0]["id"] == "renamed-route"


def test_a_second_console_on_the_same_state_dir_is_refused(env) -> None:
    from zaaf_console.apply_file import ApplyFileError

    with pytest.raises(ApplyFileError) as error:
        env.start()
    assert error.value.code == "state_dir_in_use"


def test_a_dangling_started_record_is_reconciled_at_startup(env) -> None:
    env.client.app.state.services.apply.applier.close()
    sha = sha256_hex(env.live.read_bytes())
    crashed = op_id()
    AuditLog(env.state).append({
        "kind": "apply", "phase": "started", "operation_id": crashed, "user": "admin", "draft_version": 2,
        "history_id": None, "sha_before": sha, "sha_after": "c" * 64, "generation_before": 1,
    })
    client = env.restart()
    records = client.get("/api/console/activity").json()["records"]
    assert (records[0]["operation_id"], records[0]["state"], records[0]["code"]) == (crashed, "rejected", "interrupted")
    outcome = client.get(f"/api/console/apply/{crashed}")
    assert outcome.status_code == 200 and outcome.json()["state"] == "rejected" and outcome.json()["code"] == "interrupted"
    # Retrying the interrupted operation replays its outcome; it is never run again.
    replay = post_apply(client, 2, operation_id=crashed)
    assert replay.status_code == 200 and replay.json()["code"] == "interrupted"


def test_startup_reconcile_looks_past_records_written_after_the_crash(env) -> None:
    """Task 4 review I4: a reauth_failed after the interrupted `started` must not hide it."""
    env.client.app.state.services.apply.applier.close()
    sha = sha256_hex(env.live.read_bytes())
    crashed = op_id()
    log = AuditLog(env.state)
    log.append({"kind": "apply", "phase": "started", "operation_id": crashed, "user": "admin", "draft_version": 2,
                "history_id": None, "sha_before": sha, "sha_after": "c" * 64, "generation_before": 1})
    log.append({"kind": "reauth_failed", "phase": "single", "user": "admin", "http_status": 403, "duration_ms": 5})
    client = env.restart()
    records = client.get("/api/console/activity?kind=apply").json()["records"]
    assert [(r["operation_id"], r["state"], r["code"]) for r in records] == [(crashed, "rejected", "interrupted")]


def test_audit_records_carry_http_status_and_duration(apply_env) -> None:
    """Task 4 review M6 / spec §3.5."""
    client, gateway, live, clock = apply_env
    post_apply(client, edit_draft(client, rename_first_route))
    gateway.ready = False
    post_apply(client, edit_draft(client, lambda d: d["spec"]["routes"][0].update(id="third")))
    gateway.ready = True
    clock.advance(11 * 60)
    post_apply(client, edit_draft(client, lambda d: d["spec"]["routes"][0].update(id="fourth")), password="wrong")
    records = client.get("/api/console/activity").json()["records"]
    assert [(r["kind"], r["http_status"]) for r in records] == [
        ("reauth_failed", 403), ("apply_refused", 503), ("apply", 200),
    ]
    assert all(type(r["duration_ms"]) is int and r["duration_ms"] >= 0 for r in records)
    assert "wrong" not in json.dumps(records)


# --- in flight from the moment the request is accepted (console polling, U3b Task 9) -----------------


class GatedRunner:
    """The real gatewayd runner, but `check_bytes` waits until the test lets it go."""

    def __init__(self, gatewayd_bin: Path) -> None:
        from zaaf_console.gatewayd import GatewaydRunner

        self.real = GatewaydRunner(gatewayd_bin)
        self.entered = threading.Event()
        self.proceed = threading.Event()

    async def check_bytes(self, data: bytes):
        self.entered.set()
        while not self.proceed.is_set():
            await asyncio.sleep(0.01)
        return await self.real.check_bytes(data)

    def __getattr__(self, name: str):
        return getattr(self.real, name)


def test_a_poll_during_a_slow_check_is_409_never_404(env) -> None:
    env.runner = GatedRunner(env.gatewayd_bin)
    client = env.restart()
    version = edit_draft(client, rename_first_route)
    uid = op_id()
    answers: list = []
    worker = threading.Thread(target=lambda: answers.append(post_apply(client, version, operation_id=uid)))
    worker.start()
    try:
        assert env.runner.entered.wait(10)
        polled = client.get(f"/api/console/apply/{uid}")
        assert polled.status_code == 409 and polled.json()["code"] == "apply_in_progress"
    finally:
        env.runner.proceed.set()
        worker.join(20)
    assert answers[0].status_code == 200 and answers[0].json()["state"] == "active"
    done = client.get(f"/api/console/apply/{uid}")
    assert done.status_code == 200 and done.json() == answers[0].json()


def test_a_poll_during_reauth_hashing_is_409_never_404(env, monkeypatch) -> None:
    client, clock = env.client, env.clock
    auth = client.app.state.services.auth
    entered, proceed = threading.Event(), threading.Event()
    real_verify = auth.verify

    def slow_verify(username: str, password: str):
        entered.set()
        proceed.wait(10)
        return real_verify(username, password)

    monkeypatch.setattr(auth, "verify", slow_verify)
    clock.advance(11 * 60)
    version = edit_draft(client, rename_first_route)
    uid = op_id()
    answers: list = []
    worker = threading.Thread(
        target=lambda: answers.append(post_apply(client, version, operation_id=uid, password="wrong"))
    )
    worker.start()
    try:
        assert entered.wait(10)
        polled = client.get(f"/api/console/apply/{uid}")
        assert polled.status_code == 409 and polled.json()["code"] == "apply_in_progress"
        same = post_apply(client, version, operation_id=uid)
        assert same.status_code == 409 and same.json()["code"] == "apply_in_progress"
    finally:
        proceed.set()
        worker.join(20)
    assert answers[0].status_code == 403 and answers[0].json()["code"] == "reauth_failed"
    # Refused: released and not stored, so a poll is 404 and a retry is evaluated again.
    assert client.get(f"/api/console/apply/{uid}").json()["code"] == "operation_unknown"
    retried = post_apply(client, version, operation_id=uid, password=NEW_PASSWORD)
    assert retried.status_code == 200 and retried.json()["state"] == "active"


def test_a_refused_request_releases_its_claim(apply_env) -> None:
    client, *_ = apply_env
    uid = op_id()
    for refused in (
        client.post("/api/console/apply", json={"operation_id": uid, "draft_version": 1}, headers=CSRF),  # 428
        post_apply(client, 1, operation_id=uid, if_match='"7"'),  # 412
        post_rollback(client, "0000000000001-aaaaaaaaaaaa", 0, operation_id=uid),  # 404 history_not_found
        post_adopt(client, 5, operation_id=uid),  # 412 under the applier lock
    ):
        assert refused.status_code in (404, 412, 428)
        assert client.get(f"/api/console/apply/{uid}").json()["code"] == "operation_unknown"
    assert client.app.state.services.apply.applier.in_flight(uid) is False


# --- U3a fix wave: Task 5 review I1 and I2 ---------------------------------------------------------


@pytest.mark.parametrize(("code", "status"), [("file_write_failed", 500), ("live_file_bind_mounted", 409)])
def test_a_write_time_refusal_is_not_replayed(env, monkeypatch, code: str, status: int) -> None:
    """Task 5 review I1 / contract §1: a refusal (nothing written) is not stored; a retry runs again."""
    from zaaf_console.apply_file import ApplyFileError, LiveFile

    real_replace = LiveFile.replace
    failures = [code]

    def replace_once(self, data, *, expected_sha256):
        if failures:
            raise ApplyFileError(failures.pop(), "The live configuration could not be written.")
        return real_replace(self, data, expected_sha256=expected_sha256)

    monkeypatch.setattr(LiveFile, "replace", replace_once)
    client = env.client
    version = edit_draft(client, rename_first_route)
    uid = op_id()
    first = post_apply(client, version, operation_id=uid)
    assert first.status_code == status and first.json()["code"] == code
    assert client.get(f"/api/console/apply/{uid}").status_code == 404
    client = env.restart()
    assert client.get(f"/api/console/apply/{uid}").status_code == 404
    retry = post_apply(client, version, operation_id=uid)
    assert retry.status_code == 200 and retry.json()["state"] == "active"
    records = client.get(f"/api/console/activity?kind=apply").json()["records"]
    assert [(r["state"], r["http_status"]) for r in records] == [("active", 200), ("refused", status)]


def test_runtime_shows_no_drift_while_an_apply_runs(env) -> None:
    """Task 5 review I2: no false "changed outside the console" while the reload is running."""
    client, gateway = env.client, env.gateway
    gateway.reload_replies = [Reply(200, {"generation": 2, "previous": 1, "changed": True, "warnings": []}, delay=1.5)]
    version = edit_draft(client, rename_first_route)
    answers: list = []
    worker = threading.Thread(target=lambda: answers.append(post_apply(client, version)))
    worker.start()
    try:
        for _ in range(200):
            if any(target == "/v1/reload" for _, target, _ in gateway.fake.requests):
                break
            threading.Event().wait(0.01)
        during = client.get("/api/console/runtime").json()
    finally:
        worker.join(20)
    assert during["runtime"]["flags"]["drift"] is False and during["runtime"]["flags"]["apply_in_progress"] is True
    assert during["apply"] == {"enabled": False, "reason": "apply_in_progress"}
    assert answers[0].json()["state"] == "active"
    after = client.get("/api/console/runtime").json()
    assert after["runtime"]["flags"]["drift"] is False and after["apply"] == {"enabled": True, "reason": None}


def test_an_operation_id_of_another_kind_is_a_conflict(apply_env) -> None:
    """Task 4 review M4: an id is replayed only by the route that ran it."""
    client = apply_env[0]
    uid = op_id()
    assert post_apply(client, edit_draft(client, rename_first_route), operation_id=uid).status_code == 200
    adopt = post_adopt(client, 1, operation_id=uid)
    assert adopt.status_code == 409 and adopt.json()["code"] == "operation_conflict"
    history_id = client.get("/api/console/history").json()["entries"][-1]["history_id"]
    rollback = post_rollback(client, history_id, 1, operation_id=uid)
    assert rollback.status_code == 409 and rollback.json()["code"] == "operation_conflict"
    assert post_apply(client, 2, operation_id=uid).status_code == 200  # the same route still replays


def test_a_poll_settles_a_deferred_reconcile(env) -> None:
    """Task 4 review M3: an operation reconcile could not settle is 409 while it waits, then its outcome."""
    import time

    client = env.client
    client.app.state.services.apply.applier.close()
    old = env.live.read_bytes()
    changed = copy.deepcopy(EXAMPLE)
    rename_first_route(changed)
    new = serialise(changed)
    crashed = op_id()
    AuditLog(env.state).append({
        "kind": "apply", "phase": "started", "operation_id": crashed, "user": "admin", "draft_version": 2,
        "history_id": None, "sha_before": sha256_hex(old), "sha_after": sha256_hex(new), "generation_before": 1,
    })
    env.live.write_bytes(new)
    env.gateway.last_reload = {"at_ms": int(time.time() * 1000) - 600_000, "trigger": "admin", "result": "ok",
                               "problems": []}
    client = env.restart()
    waiting = client.get(f"/api/console/apply/{crashed}")
    assert waiting.status_code == 409 and waiting.json()["code"] == "apply_in_progress"
    env.gateway._load()  # the interrupted reload published
    done = client.get(f"/api/console/apply/{crashed}")
    assert done.status_code == 200 and (done.json()["state"], done.json()["code"]) == ("active", "interrupted")


# --- U3a final review I1: a damaged audit line never takes down Apply, Rollback, Adopt or startup ----


def test_a_garbled_audit_line_does_not_stop_apply_rollback_or_adopt(env) -> None:
    client = env.client
    first = op_id()
    assert post_apply(client, edit_draft(client, rename_first_route), operation_id=first).status_code == 200
    audit = env.state / "audit.jsonl"
    lines = audit.read_bytes().splitlines(keepends=True)
    lines[0] = lines[0][:40]  # a short write left a partial line; the next record is glued onto it
    audit.write_bytes(b"".join(lines))
    applied = post_apply(client, edit_draft(client, lambda d: d["spec"]["routes"][0].update(id="again")))
    assert applied.status_code == 200 and applied.json()["state"] == "active"
    history_id = client.get("/api/console/history").json()["entries"][-1]["history_id"]
    rolled = post_rollback(client, history_id, 2)
    assert rolled.status_code == 200 and rolled.json()["state"] == "active"
    adopted = post_adopt(client, 3)
    assert adopted.status_code == 200
    assert client.get("/api/console/activity").status_code == 200
    assert client.get(f"/api/console/apply/{op_id()}").status_code == 404
    assert post_apply(client, 2, operation_id=first).json()["state"] == "active"  # still replayed
    assert not client.app.state.services.apply.audit.verify()


def test_a_torn_last_audit_line_does_not_stop_the_console_starting(env) -> None:
    client = env.client
    first = op_id()
    assert post_apply(client, edit_draft(client, rename_first_route), operation_id=first).status_code == 200
    audit = env.state / "audit.jsonl"
    audit.write_bytes(audit.read_bytes()[:-30])  # power loss during the `finished` write
    client = env.restart()
    applied = post_apply(client, edit_draft(client, lambda d: d["spec"]["routes"][0].update(id="again")))
    assert applied.status_code == 200 and applied.json()["state"] == "active"
    assert client.app.state.services.apply.audit.verify()


def test_a_short_audit_write_is_refused_and_leaves_nothing_behind(env, monkeypatch) -> None:
    """The disk filled up during the `started` write: nothing is written to the live file or the log."""
    import errno

    import zaaf_console.audit as audit_module

    client = env.client
    assert post_apply(client, edit_draft(client, rename_first_route)).status_code == 200
    audit = env.state / "audit.jsonl"
    before_log, before_live = audit.read_bytes(), env.live.read_bytes()
    real_write = os.write
    calls: list[int] = []

    def full_disk(fd: int, data) -> int:
        calls.append(1)
        if len(calls) == 1:
            return real_write(fd, bytes(data)[:20])
        raise OSError(errno.ENOSPC, "No space left on device")

    version = edit_draft(client, lambda d: d["spec"]["routes"][0].update(id="again"))
    monkeypatch.setattr(audit_module.os, "write", full_disk)
    refused = post_apply(client, version)
    monkeypatch.setattr(audit_module.os, "write", real_write)
    assert refused.status_code == 500 and refused.json()["code"] == "audit_unavailable"
    assert audit.read_bytes() == before_log and env.live.read_bytes() == before_live
    assert post_apply(client, version).json()["state"] == "active"
    assert client.app.state.services.apply.audit.verify()


# --- U3a final review I2 (contract §7, §8): a deferred reconcile is running, never drift ---------------


def _crash_mid_reload(env) -> str:
    """A console that stopped after its live write, while the reload may still run."""
    import time

    env.client.app.state.services.apply.applier.close()
    old = env.live.read_bytes()
    changed = copy.deepcopy(EXAMPLE)
    rename_first_route(changed)
    new = serialise(changed)
    crashed = op_id()
    AuditLog(env.state).append({
        "kind": "apply", "phase": "started", "operation_id": crashed, "user": "admin", "draft_version": 2,
        "history_id": None, "sha_before": sha256_hex(old), "sha_after": sha256_hex(new), "generation_before": 1,
    })
    env.live.write_bytes(new)
    env.gateway.last_reload = {"at_ms": int(time.time() * 1000) - 600_000, "trigger": "admin", "result": "ok",
                               "problems": []}
    return crashed


def test_a_deferred_reconcile_is_reported_as_running_never_as_drift(env) -> None:
    crashed = _crash_mid_reload(env)
    client = env.restart()
    runtime = client.get("/api/console/runtime").json()
    flags = runtime["runtime"]["flags"]
    assert flags["apply_in_progress"] is True
    assert flags["drift"] is False and flags["file_ahead_of_runtime"] is False
    assert runtime["apply"] == {"enabled": False, "reason": "apply_in_progress"}
    context = client.get("/api/console/context").json()
    assert context["capabilities"]["apply"] == {"enabled": False, "reason": "apply_in_progress"}
    assert client.get(f"/api/console/apply/{crashed}").status_code == 409


def test_a_runtime_poll_settles_a_deferred_reconcile_and_moves_the_base(env, monkeypatch) -> None:
    import zaaf_console.applier as applier_module

    crashed = _crash_mid_reload(env)
    client = env.restart()
    monkeypatch.setattr(applier_module, "RECONCILE_RETRY_SECONDS", 0.0)
    assert client.get("/api/console/runtime").json()["runtime"]["flags"]["apply_in_progress"] is True
    assert client.get("/api/console/draft").json()["base"]["spec"]["routes"][0]["id"] != "renamed-route"
    env.gateway._load()  # the interrupted reload published
    runtime = client.get("/api/console/runtime").json()  # the poll retries the reconcile
    assert runtime["runtime"]["flags"]["apply_in_progress"] is False and runtime["runtime"]["flags"]["in_sync"] is True
    assert runtime["apply"] == {"enabled": True, "reason": None}
    assert runtime["runtime"]["applied"]["sha256"] == sha256_hex(env.live.read_bytes())
    done = client.get(f"/api/console/apply/{crashed}").json()
    assert (done["state"], done["code"]) == ("active", "interrupted")
    assert client.get("/api/console/draft").json()["base"]["spec"]["routes"][0]["id"] == "renamed-route"


def test_a_settled_reconcile_found_by_a_result_poll_moves_the_base(env) -> None:
    """Probe P3: the outcome closed by `GET /apply/{id}` moves the diff base too."""
    crashed = _crash_mid_reload(env)
    client = env.restart()
    env.gateway._load()
    done = client.get(f"/api/console/apply/{crashed}")
    assert done.status_code == 200 and done.json()["state"] == "active"
    assert client.get("/api/console/draft").json()["base"]["spec"]["routes"][0]["id"] == "renamed-route"
    assert client.get("/api/console/diff").json()["changes"] != []  # the draft is kept; the base moved


# --- U3a final review I3 (contract §1, §8): a replay never answers 412, for Rollback too ----------------


def test_a_rollback_retry_that_races_the_first_finish_replays_never_412(env, monkeypatch) -> None:
    """The retry's audit lookup began while the first rollback ran; it finished before the claim."""
    client = env.client
    assert post_apply(client, edit_draft(client, rename_first_route)).status_code == 200
    history_id = client.get("/api/console/history").json()["entries"][-1]["history_id"]
    uid = op_id()
    first = post_rollback(client, history_id, 1, operation_id=uid)
    assert first.status_code == 200 and first.json()["state"] == "active"
    generation = env.gateway.generation
    applier = client.app.state.services.apply.applier
    real_stored = applier.stored_outcome
    lookups: list[str] = []

    def lookup_before_the_finish(operation_id: str):
        lookups.append(operation_id)
        return None if len(lookups) == 1 else real_stored(operation_id)  # scanned before the outcome was stored

    monkeypatch.setattr(applier, "stored_outcome", lookup_before_the_finish)
    retry = post_rollback(client, history_id, 1, operation_id=uid)  # the If-Match the first one reviewed
    assert retry.status_code == 200 and retry.json() == first.json()
    assert env.gateway.generation == generation and applier.in_flight(uid) is False


def test_a_racing_retry_of_another_kind_is_still_a_conflict(env, monkeypatch) -> None:
    client = env.client
    uid = op_id()
    assert post_apply(client, edit_draft(client, rename_first_route), operation_id=uid).status_code == 200
    applier = client.app.state.services.apply.applier
    monkeypatch.setattr(applier, "stored_outcome", lambda _operation_id: None)
    history_id = client.get("/api/console/history").json()["entries"][-1]["history_id"]
    conflict = post_rollback(client, history_id, 1, operation_id=uid)
    assert conflict.status_code == 409 and conflict.json()["code"] == "operation_conflict"
    assert applier.in_flight(uid) is False


# --- contract §8: 409 live_file_mismatch, and the operator's way out (README "Recovering") -------------


def test_a_gateway_not_serving_the_live_file_is_live_file_mismatch(env) -> None:
    client, gateway = env.client, env.gateway
    version = edit_draft(client, rename_first_route)
    before = env.live.read_bytes()
    gateway.active_sha = "f" * 64  # gatewayd runs other bytes than the (applied) live file
    assert client.get("/api/console/runtime").json()["apply"]["reason"] == "live_file_mismatch"
    refused = post_apply(client, version)
    assert refused.status_code == 409 and refused.json()["code"] == "live_file_mismatch"
    assert refused.headers["content-type"].startswith("application/problem+json") and refused.json()["errors"] == []
    history_id = client.get("/api/console/history").json()["entries"][-1]["history_id"]
    rolled = post_rollback(client, history_id, 0)
    assert rolled.status_code == 409 and rolled.json()["code"] == "live_file_mismatch"
    assert env.live.read_bytes() == before
    gateway._load()  # the way out: `gatewayd reload` (or a restart) so it serves the live file
    assert post_apply(client, version).json()["state"] == "active"


def _unknown_after_a_reload_that_never_ran(env) -> tuple[bytes, bytes]:
    """An apply whose reload answer was lost and never ran: `unknown`, the file keeps the new bytes."""
    client = env.client
    client.app.state.services.apply.applier._verify_window = 0.3
    old = env.live.read_bytes()
    env.gateway.reload_replies = [Reply(500, {}, close_without_answer=True)]  # nothing recorded, nothing loaded
    result = post_apply(client, edit_draft(client, rename_first_route)).json()
    assert (result["state"], result["code"]) == ("unknown", "socket_error")
    return old, env.live.read_bytes()


def test_unknown_where_the_reload_never_ran_is_drift_then_mismatch_until_gatewayd_reloads(env) -> None:
    client = env.client
    _old, new = _unknown_after_a_reload_that_never_ran(env)
    assert client.get("/api/console/runtime").json()["apply"]["reason"] == "live_config_drift"
    refused = post_apply(client, edit_draft(client, lambda d: d["spec"]["routes"][0].update(id="third")))
    assert refused.status_code == 409 and refused.json()["code"] == "live_config_drift"
    assert post_adopt(client, 0).status_code == 200  # the live file (the new bytes) becomes the applied base
    assert client.get("/api/console/runtime").json()["apply"]["reason"] == "live_file_mismatch"
    version = edit_draft(client, lambda d: d["spec"]["routes"][0].update(id="fourth"))
    assert post_apply(client, version).json()["code"] == "live_file_mismatch"
    env.gateway._load()  # `gatewayd reload`: the runtime now serves the adopted file
    assert sha256_hex(new) == env.gateway.active_sha
    assert client.get("/api/console/runtime").json()["apply"] == {"enabled": True, "reason": None}
    assert post_apply(client, version).json()["state"] == "active"


def test_unknown_where_the_reload_never_ran_is_undone_by_restoring_the_previous_file(env) -> None:
    client = env.client
    old, _new = _unknown_after_a_reload_that_never_ran(env)
    env.live.write_bytes(old)  # restore the previous revision by hand: the bytes gatewayd still serves
    assert client.get("/api/console/runtime").json()["apply"] == {"enabled": True, "reason": None}


def test_unknown_where_the_reload_did_run_is_closed_by_adopt(env) -> None:
    client = env.client
    _old, new = _unknown_after_a_reload_that_never_ran(env)
    env.gateway._load()  # it did run after all (Runtime shows the new sha active)
    assert client.get("/api/console/runtime").json()["runtime"]["status"]["config_sha256"] == sha256_hex(new)
    assert client.get("/api/console/runtime").json()["apply"]["reason"] == "live_config_drift"
    assert post_adopt(client, 0).status_code == 200
    assert client.get("/api/console/runtime").json()["apply"] == {"enabled": True, "reason": None}
