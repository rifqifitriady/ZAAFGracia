"""Tests of the scripted fake control plane (managed-fake-stack.py): what the browser scenarios rely on."""

from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import threading
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent / "managed-fake-stack.py"
spec = importlib.util.spec_from_file_location("managed_fake_stack", SCRIPT)
assert spec is not None and spec.loader is not None
stack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stack)

PAYMENTS = stack.PAYMENTS


def token(subject: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"sub": subject}).encode()).decode().rstrip("=")
    return f"x.{payload}.y"


@pytest.fixture
def cp():
    stack.STATE.clear()
    stack.STATE.update(stack.default_state())
    stack.STATE.update(stack.editing_state())
    server = stack.Server(("127.0.0.1", 0), stack.ControlPlane)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    port = server.server_address[1]

    def call(method: str, path: str, user: str, body: object = None, headers: dict[str, str] | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        raw = None if body is None else json.dumps(body)
        sent = {"authorization": f"Bearer {token(user)}", "content-type": "application/json", **(headers or {})}
        connection.request(method, "/api/v1" + path, body=raw, headers=sent)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, (json.loads(data) if data else None), dict(response.getheaders())

    yield call
    server.shutdown()
    server.server_close()


DRAFT = f"/deployment-sets/{PAYMENTS}/draft"
VALIDATE = f"/deployment-sets/{PAYMENTS}/draft/validate"
PUBLISH = f"/deployment-sets/{PAYMENTS}/publish"


def edited(host: str) -> dict:
    return {"document": stack.with_host(stack.EXAMPLE, host)}


def test_the_draft_is_read_by_an_editor_and_not_by_a_viewer(cp):
    status, body, headers = cp("GET", DRAFT, "ed")
    assert status == 200 and body["version"] == 3 and body["document"] == stack.EXAMPLE
    assert headers["ETag"] == '"3"' and body["content_sha256"] == stack.sha_of(stack.EXAMPLE) and body["validation"] is None
    status, body, _ = cp("GET", DRAFT, "vera")
    assert status == 403 and body["code"] == "forbidden"


def test_saving_the_draft_needs_the_version_and_moves_it_on(cp):
    assert cp("PUT", DRAFT, "ed", edited("a.example"))[0] == 428
    status, body, _ = cp("PUT", DRAFT, "ed", edited("a.example"), {"If-Match": "nonsense"})
    assert status == 400 and body["code"] == "if_match_invalid"
    status, body, headers = cp("PUT", DRAFT, "ed", edited("a.example"), {"If-Match": '"3"'})
    assert status == 200 and body["version"] == 4 and headers["ETag"] == '"4"'
    assert body["content_sha256"] == stack.sha_of(stack.with_host(stack.EXAMPLE, "a.example"))
    status, body, headers = cp("PUT", DRAFT, "ed", edited("b.example"), {"If-Match": '"3"'})
    assert status == 412 and body["code"] == "version_conflict" and headers["ETag"] == '"4"'
    assert cp("PUT", DRAFT, "vera", edited("c.example"), {"If-Match": '"4"'})[0] == 403


def test_validate_then_publish_makes_the_next_generation_with_a_canary_rollout(cp):
    cp("PUT", DRAFT, "ed", edited("new.example"), {"If-Match": '"3"'})
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    assert status == 409 and body["code"] == "not_validated"
    status, body, _ = cp("POST", VALIDATE, "ed")
    assert status == 200 and body["valid"] is True and body["draft_version"] == 4 and body["validation_scope"] == "static"
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"4"'})
    assert status == 412 and body["code"] == "generation_conflict"
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 3}, {"If-Match": '"5"'})
    assert status == 412 and body["code"] == "version_conflict"
    status, body, headers = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    assert status == 201 and body["generation"] == 6 and headers["ETag"] == '"6"' and "document" not in body
    assert body["rollout"]["mode"] == "canary" and body["rollout"]["state"] == "canary" and body["rollout"]["cohort_size"] == 1
    assert cp("GET", f"/deployment-sets/{PAYMENTS}", "pub")[1]["generation"] == 6
    # The same content again is no change.
    cp("POST", VALIDATE, "ed")
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"6"'})
    assert status == 409 and body["code"] == "no_changes"


def test_an_invalid_draft_is_reported_with_its_pointers_and_cannot_be_published(cp):
    document = stack.with_host(stack.EXAMPLE, "x.example")
    document["spec"]["routes"][0]["id"] = "bad-route"
    cp("PUT", DRAFT, "ed", {"document": document}, {"If-Match": '"3"'})
    status, body, _ = cp("POST", VALIDATE, "ed")
    assert status == 200 and body["valid"] is False and body["errors"][0]["pointer"] == "/spec/routes/0"
    assert cp("GET", DRAFT, "ed")[1]["validation"]["valid"] is False
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    assert status == 409 and body["code"] == "not_validated"


def test_roles_are_checked_on_every_write(cp):
    assert cp("POST", VALIDATE, "vera")[0] == 403
    cp("PUT", DRAFT, "ed", edited("r.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    assert cp("POST", PUBLISH, "ed", {"draft_version": 4}, {"If-Match": '"5"'})[0] == 403
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 4, "rollout": {"mode": "immediate"}}, {"If-Match": '"5"'})
    assert status == 403 and body["required_role"] == "admin"


def test_only_a_global_admin_creates_a_set_and_a_taken_name_is_refused(cp):
    status, created, _ = cp("POST", "/deployment-sets", "adm", {"name": "edge-eu"})
    assert status == 201 and created["name"] == "edge-eu" and created["generation"] == 0 and created["draft_version"] == 0
    assert cp("POST", "/deployment-sets", "adm", {"name": "edge-eu"})[1]["code"] == "deployment_set_exists"
    assert cp("POST", "/deployment-sets", "ed", {"name": "edge-us"})[0] == 403
    assert cp("POST", "/deployment-sets", "adm", {"name": "Bad Name"})[0] == 422
    assert cp("GET", f"/deployment-sets/{created['id']}", "adm")[0] == 200


def test_a_fault_is_used_once(cp):
    stack.STATE["write_faults"] = [{"match": "PUT draft", "mode": "reject", "status": 503, "body": {"code": "database_unavailable"}}]
    assert cp("PUT", DRAFT, "ed", edited("a.example"), {"If-Match": '"3"'})[0] == 503
    assert cp("GET", DRAFT, "ed")[1]["version"] == 3
    assert cp("PUT", DRAFT, "ed", edited("a.example"), {"If-Match": '"3"'})[0] == 200


def test_a_dropped_answer_leaves_the_write_committed_or_not_as_asked(cp):
    cp("PUT", DRAFT, "ed", edited("d.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    stack.STATE["write_faults"] = [{"match": "POST publish", "mode": "drop"}]
    with pytest.raises((http.client.RemoteDisconnected, ConnectionError)):
        cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    assert cp("GET", f"/deployment-sets/{PAYMENTS}", "pub")[1]["generation"] == 6
    cp("PUT", DRAFT, "ed", edited("e.example"), {"If-Match": '"4"'})
    cp("POST", VALIDATE, "ed")
    stack.STATE["write_faults"] = [{"match": "POST publish", "mode": "drop_uncommitted"}]
    with pytest.raises((http.client.RemoteDisconnected, ConnectionError)):
        cp("POST", PUBLISH, "pub", {"draft_version": 5}, {"If-Match": '"6"'})
    assert cp("GET", f"/deployment-sets/{PAYMENTS}", "pub")[1]["generation"] == 6


def test_the_fleet_advances_one_step_at_a_time(cp):
    cp("PUT", DRAFT, "ed", edited("f.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    nodes = lambda: {n["node_id"]: n for n in cp("GET", f"/deployment-sets/{PAYMENTS}/nodes", "pub")[1]["items"]}  # noqa: E731
    assert nodes()["node-a"]["active"]["generation"] == 5 and nodes()["node-a"]["desired"]["generation"] == 6
    stack.advance(stack.STATE, PAYMENTS)
    assert nodes()["node-a"]["active"]["generation"] == 6 and nodes()["node-b"]["active"]["generation"] == 5
    assert cp("GET", f"/deployment-sets/{PAYMENTS}/rollouts", "pub")[1]["items"][0]["state"] == "canary"
    stack.advance(stack.STATE, PAYMENTS)
    assert cp("GET", f"/deployment-sets/{PAYMENTS}/rollouts", "pub")[1]["items"][0]["state"] == "promoted"
    stack.advance(stack.STATE, PAYMENTS)
    assert nodes()["node-b"]["active"]["generation"] == 6


def test_the_nodes_answer_names_the_newest_rollout_as_the_control_plane_does(cp):
    answer = lambda: cp("GET", f"/deployment-sets/{PAYMENTS}/nodes", "pub")[1]  # noqa: E731
    assert answer()["rollout"]["target_generation"] == 5 and answer()["rollout"]["state"] == "promoted"
    cp("PUT", DRAFT, "ed", edited("g.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    newest = cp("GET", f"/deployment-sets/{PAYMENTS}/rollouts", "pub")[1]["items"][0]
    assert answer()["rollout"] == {"id": newest["id"], "state": "canary", "mode": "canary", "target_generation": 6, "baseline_generation": 5}
    stack.advance(stack.STATE, PAYMENTS)
    stack.advance(stack.STATE, PAYMENTS)
    assert answer()["rollout"]["state"] == "promoted"


def test_another_person_can_save_or_publish_in_between(cp):
    stack.other_saves(stack.STATE, PAYMENTS)
    status, body, _ = cp("PUT", DRAFT, "ed", edited("mine.example"), {"If-Match": '"3"'})
    assert status == 412 and body["code"] == "version_conflict"
    stack.other_publishes(stack.STATE, PAYMENTS)
    assert cp("GET", f"/deployment-sets/{PAYMENTS}", "pub")[1]["generation"] == 6


def test_a_set_with_no_canary_node_publishes_straight_to_promoted(cp):
    for item in stack.STATE["nodes"][PAYMENTS]["items"]:
        item["canary"] = False
    cp("PUT", DRAFT, "ed", edited("p.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    assert status == 201 and body["rollout"]["mode"] == "immediate" and body["rollout"]["state"] == "promoted" and body["rollout"]["cohort_size"] == 0
    detail = cp("GET", f"/deployment-sets/{PAYMENTS}/rollouts/{body['rollout']['id']}", "pub")[1]
    assert detail["baseline"]["generation"] == 5 and detail["promoted_by"] == "pub" and detail["ended_at"] is not None
    assert {n["desired"]["generation"] for n in cp("GET", f"/deployment-sets/{PAYMENTS}/nodes", "pub")[1]["items"]} == {6}


def test_an_immediate_publish_by_an_admin_skips_the_canary(cp):
    cp("PUT", DRAFT, "ed", edited("q.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    status, body, _ = cp("POST", PUBLISH, "adm", {"draft_version": 4, "rollout": {"mode": "immediate"}}, {"If-Match": '"5"'})
    assert status == 201 and body["rollout"]["mode"] == "immediate" and body["rollout"]["state"] == "promoted"


def test_the_body_and_the_order_of_checks_follow_the_control_plane(cp):
    assert cp("POST", PUBLISH, "pub", {"draft_version": 3}, {"If-Match": '"5"'})[1]["code"] == "not_validated"
    cp("POST", VALIDATE, "ed")
    for bad in ({"draft_version": "3"}, {"draft_version": True}, {"draft_version": -1}, {"draft_version": 3, "extra": 1}, {"draft_version": 3, "rollout": {"mode": "fast"}}, {}):
        assert cp("POST", PUBLISH, "pub", bad, {"If-Match": '"5"'})[0] == 422
    assert cp("PUT", DRAFT, "ed", {"document": [], "x": 1}, {"If-Match": '"3"'})[0] == 422
    # The version the validate call may name is optional, and a stale one is a conflict.
    assert cp("POST", VALIDATE, "ed", None, {"If-Match": '"2"'})[1]["code"] == "version_conflict"
    assert cp("POST", VALIDATE, "ed", None, {"If-Match": '"3"'})[0] == 200
    # A set whose draft has no document yet.
    search = "22222222-2222-4222-8222-222222222222"
    stack.STATE["users"]["ed"]["sets"]["search"] = "publisher"
    assert cp("POST", f"/deployment-sets/{search}/draft/validate", "ed")[1]["code"] == "draft_empty"
    assert cp("POST", f"/deployment-sets/{search}/publish", "ed", {"draft_version": 0}, {"If-Match": '"0"'})[1]["code"] == "draft_empty"


def test_the_control_server_runs_the_scenarios_and_lists_the_calls(cp):
    server = stack.Server(("127.0.0.1", 0), stack.Control)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    port = server.server_address[1]

    def control(method: str, path: str, body: object = None, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request(method, path, body=None if body is None else json.dumps(body), headers={"content-type": "application/json", **(headers or {})})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, data

    try:
        cp("PUT", DRAFT, "ed", edited("s.example"), {"If-Match": '"3"'})
        status, data = control("GET", "/calls")
        calls = json.loads(data)
        assert status == 200 and calls[-1]["method"] == "PUT" and calls[-1]["if_match"] == '"3"' and calls[-1]["sha"] == stack.sha_of(stack.with_host(stack.EXAMPLE, "s.example"))
        assert control("GET", "/calls", headers={"Origin": "http://evil.example"})[0] == 403
        assert control("POST", "/scenario", {"name": "other_saves"})[0] == 204
        assert stack.STATE["drafts"][PAYMENTS]["version"] == 5
        assert control("POST", "/scenario", {"name": "editing"})[0] == 204
        assert stack.STATE["drafts"][PAYMENTS]["version"] == 3 and stack.STATE["calls"] == [] and stack.STATE["sets"][0]["draft_version"] == 3
        assert control("POST", "/scenario", {"name": "nonsense"})[0] == 400
        assert control("POST", "/scenario", {"name": "editing", "set": "missing"})[0] == 400
        assert control("POST", "/scenario", {"name": "editing", "extra": 1})[0] == 400
        assert control("POST", "/state", {"write_faults": [{"match": "PUT draft", "mode": "drop"}]})[0] == 204
    finally:
        server.shutdown()
        server.server_close()


def test_a_delayed_answer_is_applied_at_once_and_does_not_block_others(cp):
    stack.STATE["write_faults"] = [{"match": "PUT draft", "mode": "delay", "seconds": 0.6}]
    outcome: dict = {}

    def save() -> None:
        started = time.monotonic()
        outcome["answer"] = cp("PUT", DRAFT, "ed", edited("slow.example"), {"If-Match": '"3"'})
        outcome["took"] = time.monotonic() - started

    thread = threading.Thread(target=save)
    thread.start()
    time.sleep(0.2)
    started = time.monotonic()
    status, body, _ = cp("GET", DRAFT, "ed")
    # The write is already applied, and the read did not wait for the late answer.
    assert status == 200 and body["version"] == 4 and time.monotonic() - started < 0.35
    thread.join(timeout=10)
    assert outcome["answer"][0] == 200 and outcome["answer"][1]["version"] == 4 and outcome["took"] >= 0.55


def test_a_request_stale_on_both_counts_gets_the_generation_error(cp):
    cp("PUT", DRAFT, "ed", edited("both.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    # The draft is at 4 (the request names 3) and the set is at generation 5 (the request names 4).
    status, body, headers = cp("POST", PUBLISH, "pub", {"draft_version": 3}, {"If-Match": '"4"'})
    assert status == 412 and body["code"] == "generation_conflict" and headers["ETag"] == '"5"'


def test_publishing_again_during_a_canary_supersedes_it_and_keeps_its_cohort(cp):
    cp("PUT", DRAFT, "ed", edited("one.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    first = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})[1]["rollout"]
    assert first["state"] == "canary" and first["cohort_size"] == 1
    # The canary node is no longer marked canary: the second rollout still takes it, as the open rollout's cohort.
    for item in stack.STATE["nodes"][PAYMENTS]["items"]:
        item["canary"] = False
    cp("PUT", DRAFT, "ed", edited("two.example"), {"If-Match": '"4"'})
    cp("POST", VALIDATE, "ed")
    second = cp("POST", PUBLISH, "pub", {"draft_version": 5}, {"If-Match": '"6"'})[1]["rollout"]
    assert second["mode"] == "canary" and second["state"] == "canary" and second["cohort_size"] == 1
    rollouts = cp("GET", f"/deployment-sets/{PAYMENTS}/rollouts", "pub")[1]["items"]
    assert [r["state"] for r in rollouts[:3]] == ["canary", "superseded", "promoted"]
    assert rollouts[1]["id"] == first["id"] and rollouts[1]["ended_at"] is not None
    old = cp("GET", f"/deployment-sets/{PAYMENTS}/rollouts/{first['id']}", "pub")[1]
    assert old["state"] == "superseded" and old["ended_at"] is not None and old["version"] == 2
    new = cp("GET", f"/deployment-sets/{PAYMENTS}/rollouts/{second['id']}", "pub")[1]
    assert [c["node_id"] for c in new["cohort"]] == ["node-a"]
    # The baseline is the highest promoted target (5), not the previous generation (6, still in its canary).
    assert new["baseline"]["generation"] == 5 and rollouts[0]["baseline_generation"] == 5 and new["target"]["generation"] == 7


def test_the_fleet_does_not_move_for_a_rollout_that_is_not_open(cp):
    cp("PUT", DRAFT, "ed", edited("halt.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    for newest in ("halted", "superseded"):
        stack.STATE["rollouts"][PAYMENTS][0]["state"] = newest
        before = json.dumps(stack.STATE["nodes"][PAYMENTS], sort_keys=True)
        stack.advance(stack.STATE, PAYMENTS)
        assert json.dumps(stack.STATE["nodes"][PAYMENTS], sort_keys=True) == before


def test_a_rejection_can_carry_headers(cp):
    stack.STATE["write_faults"] = [{"match": "POST validate", "mode": "reject", "status": 503, "body": {"code": "set_busy"}, "headers": {"Retry-After": "1"}}]
    status, body, headers = cp("POST", VALIDATE, "ed")
    assert status == 503 and body["code"] == "set_busy" and headers["Retry-After"] == "1"


def test_a_malformed_fault_is_refused_when_it_is_added(cp):
    server = stack.Server(("127.0.0.1", 0), stack.Control)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    port = server.server_address[1]

    def post_faults(faults: object) -> int:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request("POST", "/state", body=json.dumps({"write_faults": faults}), headers={"content-type": "application/json"})
        response = connection.getresponse()
        response.read()
        connection.close()
        return response.status

    bad: list[object] = [
        {"match": "PUT draft", "mode": "reject", "status": 503},
        "not a list",
        [{"match": "PUT draft", "mode": "delayed", "seconds": 1}],
        [{"match": "PUT draft", "mode": "reject"}],
        [{"match": "PUT draft", "mode": "reject", "status": "503"}],
        [{"match": "PUT draft", "mode": "reject", "status": 200}],
        [{"match": "PUT draft", "mode": "reject", "status": 503, "headers": {"Retry-After": 1}}],
        [{"match": "PUT draft", "mode": "reject", "status": 503, "body": "text"}],
        [{"match": "PUT draft", "mode": "delay"}],
        [{"match": "PUT draft", "mode": "delay", "seconds": -1}],
        [{"match": 7, "mode": "drop"}],
        [{"mode": "drop"}],
        [{"match": "PUT draft", "mode": "drop", "extra": 1}],
        ["drop"],
    ]
    try:
        for faults in bad:
            assert post_faults(faults) == 400, faults
        assert stack.STATE["write_faults"] == []
        good = [
            {"match": "PUT draft", "mode": "reject", "status": 503, "body": {"code": "x"}, "headers": {"Retry-After": "1"}},
            {"match": "POST publish", "mode": "drop"},
            {"match": "POST publish", "mode": "drop_uncommitted"},
            {"match": "POST publish", "mode": "delay", "seconds": 0.5},
        ]
        assert post_faults(good) == 204 and stack.STATE["write_faults"] == good
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("method", "path"),
    [("PUT", DRAFT), ("POST", VALIDATE), ("POST", PUBLISH), ("POST", "/deployment-sets")],
)
def test_a_write_that_is_not_json_is_refused_as_the_console_server_does(cp, method, path):
    """The real console answers 415 to any POST or PUT without a JSON content type, an empty body included."""
    headers = {"If-Match": '"3"', "content-type": "text/plain"}
    status, body, _ = cp(method, path, "ed", None, headers)
    assert status == 415 and body["code"] == "request_invalid"
    # Nothing was written: the draft is still at version 3.
    assert cp("GET", DRAFT, "ed")[1]["version"] == 3
    # With the header (and an empty object) the same call is not refused for its media type.
    assert cp(method, path, "ed", {}, {"If-Match": '"3"', "content-type": "application/json; charset=utf-8"})[0] != 415


ROLLOUTS = f"/deployment-sets/{PAYMENTS}/rollouts"
POLICY = f"/deployment-sets/{PAYMENTS}/policy"
ROLLBACK = f"/deployment-sets/{PAYMENTS}/rollback"


def open_one(cp) -> dict:
    """The default data plus the `editing` data and an open canary rollout of generation 6; returns the rollout detail."""
    stack.STATE.update(stack.editing_state())
    stack.open_rollout(stack.STATE, PAYMENTS)
    return stack.STATE["rollout_detail"][stack.STATE["rollouts"][PAYMENTS][0]["id"]]


def test_halting_needs_a_publisher_the_version_and_an_open_rollout(cp):
    detail = open_one(cp)
    path = f"{ROLLOUTS}/{detail['id']}/halt"
    assert cp("POST", path, "ed", {}, {"If-Match": '"1"'})[1]["code"] == "forbidden"
    assert cp("POST", path, "pub", {})[1]["code"] == "precondition_required"
    assert cp("POST", path, "pub", {}, {"If-Match": "1"})[1]["code"] == "if_match_invalid"
    status, body, headers = cp("POST", path, "pub", {}, {"If-Match": '"7"'})
    assert (status, body["code"], headers["ETag"]) == (412, "version_conflict", '"1"')
    status, body, headers = cp("POST", path, "pub", {}, {"If-Match": '"1"'})
    assert status == 200 and body["state"] == "halted" and body["version"] == 2 and headers["ETag"] == '"2"'
    assert body["halted_by"] == "pub" and body["halt_reason"] == [{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}]
    again = cp("POST", path, "pub", {}, {"If-Match": '"2"'})
    assert again[0] == 409 and again[1]["code"] == "rollout_not_open" and again[1]["state"] == "halted"
    assert stack.STATE["audit"][0]["action"] == "rollout.halt" and stack.STATE["audit"][0]["details"]["previous_state"] == "canary"
    assert cp("POST", f"{ROLLOUTS}/{'0' * 8}-0000-4000-8000-{'0' * 12}/halt", "pub", {}, {"If-Match": '"1"'})[1]["code"] == "rollout_not_found"


def test_force_promote_needs_an_admin_and_works_on_a_halted_rollout(cp):
    detail = open_one(cp)
    stack.nack(stack.STATE, PAYMENTS)
    path = f"{ROLLOUTS}/{detail['id']}/promote"
    assert cp("POST", path, "pub", {}, {"If-Match": '"2"'})[1]["code"] == "forbidden"
    status, body, _ = cp("POST", path, "adm", {}, {"If-Match": '"2"'})
    assert status == 200 and body["state"] == "promoted" and body["promoted_by"] == "adm"
    audit = stack.STATE["audit"][0]
    assert audit["action"] == "rollout.promote" and audit["details"]["forced"] is True and audit["details"]["previous_state"] == "halted"
    assert cp("POST", path, "adm", {}, {"If-Match": '"3"'})[1]["code"] == "rollout_not_open"


def test_rollback_makes_the_next_generation_from_an_old_revision(cp):
    stack.STATE.update(stack.editing_state())
    assert cp("POST", ROLLBACK, "pub", {"generation": 4, "reset_draft": False, "draft_version": None}, {"If-Match": '"5"'})[1]["code"] == "forbidden"
    assert cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": False, "draft_version": None})[1]["code"] == "precondition_required"
    bad_pair = cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": True, "draft_version": None}, {"If-Match": '"5"'})
    assert bad_pair[0] == 422 and bad_pair[1]["errors"][0]["pointer"] == "/draft_version"
    assert cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": False, "draft_version": None}, {"If-Match": '"4"'})[1]["code"] == "generation_conflict"
    assert cp("POST", ROLLBACK, "adm", {"generation": 9, "reset_draft": False, "draft_version": None}, {"If-Match": '"5"'})[1]["code"] == "revision_not_found"
    assert cp("POST", ROLLBACK, "adm", {"generation": 5, "reset_draft": False, "draft_version": None}, {"If-Match": '"5"'})[1]["code"] == "no_changes"
    assert cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": True, "draft_version": 1}, {"If-Match": '"5"'})[1]["code"] == "version_conflict"
    status, body, headers = cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": True, "draft_version": 3}, {"If-Match": '"5"'})
    assert status == 201 and body["generation"] == 6 and body["kind"] == "rollback" and body["rollback_of"] == 4
    assert body["rollout"]["mode"] == "immediate" and body["rollout"]["state"] == "promoted" and body["draft_differs"] is False
    assert headers["ETag"] == '"6"' and stack.STATE["drafts"][PAYMENTS]["version"] == 4
    assert stack.STATE["audit"][0]["action"] == "revision.rollback" and stack.STATE["audit"][0]["details"]["rollback_of"] == 4


def test_rollback_without_resetting_the_draft_says_whether_the_draft_differs(cp):
    stack.STATE.update(stack.editing_state())
    status, body, _ = cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": False, "draft_version": None}, {"If-Match": '"5"'})
    assert status == 201 and body["draft_differs"] is True and stack.STATE["drafts"][PAYMENTS]["version"] == 3


def test_a_revision_the_validator_refuses_cannot_be_rolled_back_to(cp):
    stack.STATE.update(stack.editing_state())
    stack.STATE["revisions"][PAYMENTS][1]["document"]["spec"]["routes"][0]["id"] = "bad-route"
    status, body, _ = cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": False, "draft_version": None}, {"If-Match": '"5"'})
    assert status == 422 and body["code"] == "revision_invalid" and body["errors"][0]["pointer"] == "/spec/routes/0"


def test_the_policy_is_an_admins_and_both_fields_are_required(cp):
    good = {"canary_soak_seconds": 90, "max_stale_seconds": None}
    assert cp("PUT", POLICY, "pub", good, {"If-Match": '"2"'})[1]["code"] == "forbidden"
    assert cp("PUT", POLICY, "adm", good)[1]["code"] == "precondition_required"
    for bad in ({"canary_soak_seconds": 90}, {**good, "extra": 1}, {"canary_soak_seconds": 86401, "max_stale_seconds": None},
                {"canary_soak_seconds": 90, "max_stale_seconds": 1799}, {"canary_soak_seconds": "90", "max_stale_seconds": None}):
        assert cp("PUT", POLICY, "adm", bad, {"If-Match": '"2"'})[0] == 422
    assert cp("PUT", POLICY, "adm", good, {"If-Match": '"1"'})[1]["code"] == "version_conflict"
    status, body, headers = cp("PUT", POLICY, "adm", good, {"If-Match": '"2"'})
    assert status == 200 and body["version"] == 3 and body["canary_soak_seconds"] == 90 and body["updated_by"] == "adm" and headers["ETag"] == '"3"'
    assert stack.STATE["audit"][0]["action"] == "deployment_set.policy_update"


def test_the_scenarios_of_other_people_move_the_versions_on(cp):
    detail = open_one(cp)
    stack.other_halts(stack.STATE, PAYMENTS)
    assert detail["state"] == "halted" and detail["version"] == 2 and detail["halted_by"] == "pat-publisher"
    stack.other_promotes(stack.STATE, PAYMENTS)
    assert detail["state"] == "promoted" and detail["version"] == 3 and detail["promoted_by"] == "ada-admin"
    stack.other_policy(stack.STATE, PAYMENTS)
    assert stack.STATE["policy"][PAYMENTS]["version"] == 3 and stack.STATE["policy"][PAYMENTS]["updated_by"] == "ada-admin"


def test_the_control_server_names_the_newest_rollout_and_the_identity_provider_queries(cp):
    server = stack.Server(("127.0.0.1", 0), stack.Control)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    port = server.server_address[1]

    def control(method: str, path: str, body: object = None, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request(method, path, body=None if body is None else json.dumps(body), headers={"content-type": "application/json", **(headers or {})})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, data

    stack.IDP = type("Idp", (), {"login_as": None, "deny": None, "available": True, "fail_refresh": False, "delay": 0.0, "auth_time_offset": 0, "queries": [{"prompt": "login", "max_age": "0"}]})()
    try:
        detail = open_one(cp)
        status, data = control("GET", "/rollout?set=payments")
        assert status == 200 and json.loads(data) == {"id": detail["id"], "version": 1, "state": "canary"}
        assert control("GET", "/rollout?set=missing")[0] == 400
        assert control("GET", "/rollout?set=payments", headers={"Origin": "http://evil.example"})[0] == 403
        assert json.loads(control("GET", "/idp/queries")[1]) == [{"prompt": "login", "max_age": "0"}]
        assert control("POST", "/idp", {"auth_time_offset": -300})[0] == 204 and stack.IDP.auth_time_offset == -300
        assert control("POST", "/idp", {"auth_time_offset": "x"})[0] == 400
        for name in ("open_rollout", "nack", "other_halts", "other_promotes", "other_policy"):
            stack.STATE.update(stack.editing_state())
            if name != "open_rollout":
                stack.open_rollout(stack.STATE, PAYMENTS)
            assert control("POST", "/scenario", {"name": name})[0] == 204, name
    finally:
        server.shutdown()
        server.server_close()
        stack.IDP = None
