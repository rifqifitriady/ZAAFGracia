"""Tests of the scripted fake control plane (managed-fake-stack.py): what the browser scenarios rely on."""

from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import threading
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
