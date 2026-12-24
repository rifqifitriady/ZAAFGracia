"""Halt, force promote, rollback, policy and immediate publish through the console server against the real control plane,
the step-up gate, and the per-role matrix of the new routes (spec §7, D5). Needs ZAAF_MANAGED_REAL=1."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("ZAAF_MANAGED_REAL") != "1", reason="set ZAAF_MANAGED_REAL=1 to run against the real control plane")

if os.environ.get("ZAAF_MANAGED_REAL") == "1":
    from fake_idp import FakeIdp, SigningKey
    from fastapi.testclient import TestClient
    from pki import TestCa
    from real_fleet import RealNode, nack, node_document, register_node, rollout_of, scripted_node, wait_for
    from real_stack import PgServer, RealStack, postgres_17, real_stack, variant
    from test_real_control_plane import console_for, send

SESSION_COOKIE = "__Host-zaaf_session"


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture(scope="module")
def stack(pg: PgServer, tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealStack]:
    directory = tmp_path_factory.mktemp("operations")
    ca = TestCa(directory)
    idp = FakeIdp(ca, SigningKey("rsa-1", "RS256"))
    try:
        with real_stack(directory, idp, pg=pg, ca=ca) as running:
            yield running
    finally:
        idp.stop()


@pytest.fixture
def as_user(stack: RealStack, static_dir: Path) -> Iterator[Any]:
    clients: list[TestClient] = []

    def make(sub: str) -> TestClient:
        clients.append(console_for(stack, static_dir, sub))
        return clients[-1]

    yield make
    for client in clients:
        client.__exit__(None, None, None)


# --- helpers ---------------------------------------------------------------------------------------


def open_canary(stack: RealStack, n: int) -> tuple[str, str, str]:
    """A fresh set with one registered canary node (never connected) and a published canary rollout: (set_id, rollout_id, node_id)."""
    _, set_id = stack.fresh_set()
    node_id = f"canary-{n}"
    register_node(stack, node_id, set_id, canary=True)
    published = stack.publish(variant(n), 0, 0, set_id=set_id)
    assert published.json()["rollout"]["state"] == "canary"
    return set_id, published.json()["rollout"]["id"], node_id


def etag(client: TestClient, path: str) -> str:
    response = client.get("/api/managed" + path)
    assert response.status_code == 200, response.text
    return response.headers["etag"]


def age_step_up(client: TestClient, seconds: int = 700) -> None:
    """Makes the session's last sign-in older than the window, as ten idle minutes would."""
    (session,) = client.app.state.services.sessions._sessions.values()  # noqa: SLF001
    session.stepped_up_at -= seconds


def step_up(client: TestClient, stack: RealStack, sub: str) -> str:
    """The real flow: the console starts it, the fake IdP logs the person in again, the callback comes back to the return path."""
    start = client.get("/auth/step-up", params={"return": "/sets/x/configuration/policy"}, follow_redirects=False)
    assert start.status_code == 302 and "prompt=login" in start.headers["location"]
    callback = stack.idp.authorize(start.headers["location"], sub=sub)
    jar = client.cookies
    kept = jar.get(SESSION_COOKIE)
    jar.delete(SESSION_COOKIE)  # a cross-site redirect back carries no Strict cookie
    try:
        done = client.get("/auth/callback", params=callback, follow_redirects=False)
    finally:
        jar.set(SESSION_COOKIE, kept)
    return str(done.headers["location"])


def audit(client: TestClient, set_id: str, action: str) -> list[dict[str, Any]]:
    response = client.get(f"/api/managed/audit?set_id={set_id}&action={action}&limit=200")
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


# --- halt --------------------------------------------------------------------------------------------


def test_a_publisher_halts_an_open_rollout_and_the_audit_row_names_the_publisher(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 21)
    pub = as_user("pub")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    halted = send(pub, "POST", path + "/halt", body={}, if_match=etag(pub, path))
    assert halted.status_code == 200, halted.text
    body = halted.json()
    assert body["state"] == "halted" and body["halted_by"] == "pub"
    assert body["halt_reason"] == [{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}]
    assert halted.headers["etag"] == f'"{body["version"]}"'
    (row,) = audit(pub, set_id, "rollout.halt")
    assert row["actor"] == "pub" and row["result"] == "ok" and row["details"]["rollout_id"] == rollout_id


def test_halting_a_rollout_that_is_not_open_is_409_with_its_state(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 22)
    pub = as_user("pub")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    send(pub, "POST", path + "/halt", body={}, if_match=etag(pub, path))
    again = send(pub, "POST", path + "/halt", body={}, if_match=etag(pub, path))
    assert again.status_code == 409 and again.json()["code"] == "rollout_not_open" and again.json()["state"] == "halted"


def test_a_stale_rollout_version_is_a_412_with_the_current_etag_and_nothing_changes(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 23)
    pub = as_user("pub")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    stale = send(pub, "POST", path + "/halt", body={}, if_match='"999"')
    assert stale.status_code == 412 and stale.json()["code"] == "version_conflict" and stale.headers["etag"]
    assert rollout_of(stack, set_id, rollout_id)["state"] == "canary"
    missing = send(pub, "POST", path + "/halt", body={})
    assert missing.status_code == 428 and missing.json()["code"] == "precondition_required"


# --- force promote -----------------------------------------------------------------------------------


def test_force_promote_needs_the_step_up_and_the_audit_row_says_forced(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 24)
    adm = as_user("adm")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    version = etag(adm, path)
    age_step_up(adm)
    refused = send(adm, "POST", path + "/promote", body={}, if_match=version)
    assert refused.status_code == 403 and refused.json()["code"] == "step_up_required"
    assert rollout_of(stack, set_id, rollout_id)["state"] == "canary" and audit(adm, set_id, "rollout.promote") == []  # it never reached the control plane
    assert step_up(adm, stack, "adm").endswith("?stepup=ok")
    promoted = send(adm, "POST", path + "/promote", body={}, if_match=version)
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["state"] == "promoted" and promoted.json()["promoted_by"] == "adm"
    (row,) = audit(adm, set_id, "rollout.promote")
    assert row["actor"] == "adm" and row["details"]["forced"] is True and row["details"]["previous_state"] == "canary"


def test_a_halted_rollout_can_be_force_promoted_and_a_promoted_one_cannot(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 25)
    adm = as_user("adm")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    send(adm, "POST", path + "/halt", body={}, if_match=etag(adm, path))
    promoted = send(adm, "POST", path + "/promote", body={}, if_match=etag(adm, path))
    assert promoted.status_code == 200 and promoted.json()["state"] == "promoted"
    again = send(adm, "POST", path + "/promote", body={}, if_match=etag(adm, path))
    assert again.status_code == 409 and again.json()["code"] == "rollout_not_open" and again.json()["state"] == "promoted"


def test_a_publisher_with_a_fresh_session_sees_the_control_planes_403_on_promote(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 26)
    pub = as_user("pub")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    denied = send(pub, "POST", path + "/promote", body={}, if_match=etag(pub, path))
    assert denied.status_code == 403 and denied.json()["code"] == "forbidden" and denied.json()["required_role"] == "admin"
    assert pub.get("/api/auth/session").status_code == 200  # a 403 never ends the session
    assert rollout_of(stack, set_id, rollout_id)["state"] == "canary"


# --- rollback ----------------------------------------------------------------------------------------


def two_generations(stack: RealStack) -> str:
    """A set with generation 1 and 2 published and no registered node (each is promoted at once). Returns its id."""
    _, set_id = stack.fresh_set()
    stack.publish(variant(31), 0, 0, set_id=set_id)
    stack.publish(variant(32), 1, 1, set_id=set_id)
    return set_id


@pytest.fixture(scope="module")
def refusal_set(stack: RealStack) -> str:
    """One set at generation 2 for the cases that are refused: nothing in them changes it, so they share it instead of taking a set each."""
    return two_generations(stack)


@pytest.fixture(scope="module")
def idle_set(stack: RealStack) -> str:
    """One set nobody publishes to, for the policy cases the control plane refuses."""
    return stack.fresh_set()[1]


def test_rollback_publishes_the_old_content_as_a_new_generation(stack: RealStack, as_user: Any) -> None:
    set_id = two_generations(stack)
    adm = as_user("adm")
    age_step_up(adm)
    body = {"generation": 1, "reset_draft": False, "draft_version": None}
    stale = send(adm, "POST", f"/sets/{set_id}/rollback", body=body, if_match='"2"')
    assert stale.status_code == 403 and stale.json()["code"] == "step_up_required"
    assert adm.get(f"/api/managed/sets/{set_id}").json()["generation"] == 2
    assert step_up(adm, stack, "adm").endswith("?stepup=ok")
    done = send(adm, "POST", f"/sets/{set_id}/rollback", body=body, if_match='"2"')
    assert done.status_code == 201, done.text
    result = done.json()
    assert (result["generation"], result["kind"], result["rollback_of"], result["published_by"]) == (3, "rollback", 1, "adm")
    assert result["rollout"]["mode"] == "immediate" and result["rollout"]["state"] == "promoted" and isinstance(result["draft_differs"], bool)
    first = adm.get(f"/api/managed/sets/{set_id}/revisions/1").json()
    assert result["content_sha256"] == first["content_sha256"]
    (row,) = audit(adm, set_id, "revision.rollback")
    assert row["actor"] == "adm" and row["details"]["rollback_of"] == 1 and row["details"]["reset_draft"] is False


def test_rollback_with_reset_draft_replaces_the_draft_and_needs_its_version(stack: RealStack, as_user: Any) -> None:
    set_id = two_generations(stack)
    adm = as_user("adm")
    draft = adm.get(f"/api/managed/sets/{set_id}/draft").json()
    wrong = send(adm, "POST", f"/sets/{set_id}/rollback", body={"generation": 1, "reset_draft": True, "draft_version": None}, if_match='"2"')
    assert wrong.status_code == 422 and wrong.json()["code"] == "request_invalid"
    assert any(error["pointer"] == "/draft_version" for error in wrong.json()["errors"])
    done = send(adm, "POST", f"/sets/{set_id}/rollback", body={"generation": 1, "reset_draft": True, "draft_version": draft["version"]}, if_match='"2"')
    assert done.status_code == 201 and done.json()["draft_differs"] is False
    after = adm.get(f"/api/managed/sets/{set_id}/draft").json()
    assert after["version"] == draft["version"] + 1 and after["document"]["metadata"]["name"] == "variant-31"


@pytest.mark.parametrize("generation, if_match, status, code", [
    (2, '"2"', 409, "no_changes"),          # the current content again
    (99, '"2"', 404, "revision_not_found"),
    (1, '"1"', 412, "generation_conflict"),  # someone published since the page was read
])
def test_rollback_refusals_are_the_control_planes_and_create_nothing(refusal_set: str, as_user: Any, generation: int, if_match: str, status: int, code: str) -> None:
    set_id = refusal_set
    adm = as_user("adm")
    refused = send(adm, "POST", f"/sets/{set_id}/rollback", body={"generation": generation, "reset_draft": False, "draft_version": None}, if_match=if_match)
    assert refused.status_code == status and refused.json()["code"] == code
    assert adm.get(f"/api/managed/sets/{set_id}").json()["generation"] == 2


def test_rollback_without_if_match_is_428(refusal_set: str, as_user: Any) -> None:
    set_id = refusal_set
    missing = send(as_user("adm"), "POST", f"/sets/{set_id}/rollback", body={"generation": 1, "reset_draft": False, "draft_version": None})
    assert missing.status_code == 428 and missing.json()["code"] == "precondition_required"


# --- policy ------------------------------------------------------------------------------------------


def test_the_policy_write_needs_the_step_up_and_the_policy_version(stack: RealStack, as_user: Any) -> None:
    _, set_id = stack.fresh_set()
    adm = as_user("adm")
    version = etag(adm, f"/sets/{set_id}/policy")
    body = {"canary_soak_seconds": 30, "max_stale_seconds": 3600}
    age_step_up(adm)
    assert send(adm, "PUT", f"/sets/{set_id}/policy", body=body, if_match=version).json()["code"] == "step_up_required"
    assert step_up(adm, stack, "adm").endswith("?stepup=ok")
    saved = send(adm, "PUT", f"/sets/{set_id}/policy", body=body, if_match=version)
    assert saved.status_code == 200, saved.text
    assert (saved.json()["canary_soak_seconds"], saved.json()["max_stale_seconds"], saved.json()["updated_by"]) == (30, 3600, "adm")
    assert saved.headers["etag"] == f'"{saved.json()["version"]}"'
    stale = send(adm, "PUT", f"/sets/{set_id}/policy", body=body, if_match=version)
    assert stale.status_code == 412 and stale.json()["code"] == "version_conflict"
    refused, row = audit(adm, set_id, "deployment_set.policy_update")  # newest first: the control plane audits the conflict too
    assert (refused["result"], refused["details"]["problem_code"]) == ("conflict", "version_conflict")
    assert row["result"] == "ok" and row["actor"] == "adm" and row["details"]["canary_soak_seconds"] == 30


@pytest.mark.parametrize("body", [
    {"canary_soak_seconds": 86401, "max_stale_seconds": None}, {"canary_soak_seconds": -1, "max_stale_seconds": None},
    {"canary_soak_seconds": 0, "max_stale_seconds": 1799}, {"canary_soak_seconds": 0, "max_stale_seconds": 31536001},
    {"canary_soak_seconds": 0}, {"canary_soak_seconds": "0", "max_stale_seconds": None}, {"canary_soak_seconds": 0, "max_stale_seconds": None, "x": 1},
])
def test_the_policy_bounds_are_the_control_planes_and_say_which_field(idle_set: str, as_user: Any, body: dict) -> None:
    set_id = idle_set
    adm = as_user("adm")
    refused = send(adm, "PUT", f"/sets/{set_id}/policy", body=body, if_match=etag(adm, f"/sets/{set_id}/policy"))
    assert refused.status_code == 422 and refused.json()["code"] == "request_invalid" and refused.json()["errors"]


# --- immediate publish -------------------------------------------------------------------------------


def draft_ready(stack: RealStack, set_id: str, n: int) -> int:
    put = stack.call("PUT", f"/deployment-sets/{set_id}/draft", "ed", json={"document": variant(n)}, headers={"If-Match": '"0"'})
    assert put.status_code == 200, put.text
    assert stack.call("POST", f"/deployment-sets/{set_id}/draft/validate", "ed").json()["valid"] is True
    return int(put.json()["version"])


def test_an_immediate_publish_by_an_admin_needs_the_step_up(stack: RealStack, as_user: Any) -> None:
    _, set_id = stack.fresh_set()
    register_node(stack, "canary-41", set_id, canary=True)
    version = draft_ready(stack, set_id, 41)
    adm = as_user("adm")
    body = {"draft_version": version, "rollout": {"mode": "immediate"}}
    age_step_up(adm)
    refused = send(adm, "POST", f"/sets/{set_id}/publish", body=body, if_match='"0"')
    assert refused.status_code == 403 and refused.json()["code"] == "step_up_required"
    assert adm.get(f"/api/managed/sets/{set_id}").json()["generation"] == 0
    assert step_up(adm, stack, "adm").endswith("?stepup=ok")
    done = send(adm, "POST", f"/sets/{set_id}/publish", body=body, if_match='"0"')
    assert done.status_code == 201, done.text
    assert done.json()["rollout"]["mode"] == "immediate" and done.json()["rollout"]["state"] == "promoted"  # the registered canary node was skipped


def test_a_publisher_cannot_skip_the_canary_and_the_control_planes_403_is_shown(stack: RealStack, as_user: Any) -> None:
    _, set_id = stack.fresh_set()
    version = draft_ready(stack, set_id, 42)
    pub = as_user("pub")
    denied = send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": version, "rollout": {"mode": "immediate"}}, if_match='"0"')
    assert denied.status_code == 403 and denied.json()["code"] == "forbidden" and denied.json()["required_role"] == "admin"
    assert pub.get(f"/api/managed/sets/{set_id}").json()["generation"] == 0
    explicit = send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": version, "rollout": {"mode": "canary"}}, if_match='"0"')
    assert explicit.status_code == 201 and explicit.json()["rollout"]["mode"] == "immediate" and explicit.json()["rollout"]["state"] == "promoted"  # no canary node registered: promoted at once


# --- every dangerous call after one real step-up ---------------------------------------------------------


def test_after_a_real_step_up_halt_promote_policy_immediate_publish_and_rollback_all_reach_the_control_plane(stack: RealStack, as_user: Any) -> None:
    """One administrator, one stale session, one real step-up (the console's own route and the fake IdP), then the five
    calls in the order an incident would use them. Each answer and each audit row comes from the real control plane."""
    set_id, rollout_id, _ = open_canary(stack, 71)
    adm, ed = as_user("adm"), as_user("ed")
    age_step_up(adm)
    assert step_up(adm, stack, "adm").endswith("?stepup=ok")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"

    halted = send(adm, "POST", path + "/halt", body={}, if_match=etag(adm, path))
    assert halted.status_code == 200 and halted.json()["state"] == "halted"
    promoted = send(adm, "POST", path + "/promote", body={}, if_match=etag(adm, path))
    assert promoted.status_code == 200 and promoted.json()["state"] == "promoted"
    saved = send(adm, "PUT", f"/sets/{set_id}/policy", body={"canary_soak_seconds": 0, "max_stale_seconds": None}, if_match=etag(adm, f"/sets/{set_id}/policy"))
    assert saved.status_code == 200 and saved.json()["canary_soak_seconds"] == 0

    draft = ed.get(f"/api/managed/sets/{set_id}/draft").json()
    assert send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(72)}, if_match=f'"{draft["version"]}"').status_code == 200
    assert send(ed, "POST", f"/sets/{set_id}/draft/validate").json()["valid"] is True
    version = ed.get(f"/api/managed/sets/{set_id}/draft").json()["version"]
    published = send(adm, "POST", f"/sets/{set_id}/publish", body={"draft_version": version, "rollout": {"mode": "immediate"}}, if_match='"1"')
    assert published.status_code == 201 and published.json()["generation"] == 2 and published.json()["rollout"]["mode"] == "immediate"
    rolled = send(adm, "POST", f"/sets/{set_id}/rollback", body={"generation": 1, "reset_draft": False, "draft_version": None}, if_match='"2"')
    assert rolled.status_code == 201 and rolled.json()["generation"] == 3 and rolled.json()["rollback_of"] == 1

    for action in ("rollout.halt", "rollout.promote", "deployment_set.policy_update", "revision.publish", "revision.rollback"):
        rows = [row for row in audit(adm, set_id, action) if row["result"] == "ok"]
        assert rows and rows[0]["actor"] == "adm", action  # newest first (the set's first publish was made by `pub`)


# --- the per-role matrix of the new routes ------------------------------------------------------------


def test_the_roles_below_the_required_one_get_the_control_planes_403_on_every_new_route(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 51)
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    policy = {"canary_soak_seconds": 5, "max_stale_seconds": None}
    rollback = {"generation": 1, "reset_draft": False, "draft_version": None}
    immediate = {"draft_version": 1, "rollout": {"mode": "immediate"}}
    routes: list[tuple[str, str, Any, str]] = [  # (method, path, body, role the control plane asks for)
        ("POST", path + "/halt", {}, "publisher"), ("POST", path + "/promote", {}, "admin"),
        ("POST", f"/sets/{set_id}/rollback", rollback, "admin"), ("PUT", f"/sets/{set_id}/policy", policy, "admin"),
        ("POST", f"/sets/{set_id}/publish", immediate, "admin"),
    ]
    below = {"vera": ("halt", "promote", "rollback", "policy", "publish"), "ed": ("halt", "promote", "rollback", "policy", "publish"),
             "pub": ("promote", "rollback", "policy", "publish")}
    names = ("halt", "promote", "rollback", "policy", "publish")
    for sub, denied in below.items():
        client = as_user(sub)
        for name, (method, route, body, required) in zip(names, routes, strict=True):
            if name not in denied:
                continue
            response = send(client, method, route, body=body, if_match='"1"')
            assert response.status_code == 403, (sub, name, response.text)
            # Publish asks for publisher first and for admin only when the body says immediate and the caller is a publisher.
            expected = "publisher" if name == "publish" and sub != "pub" else required
            assert response.json()["code"] == "forbidden" and response.json()["required_role"] == expected, (sub, name)
            assert client.get("/api/auth/session").status_code == 200, (sub, name)  # a 403 never ends the session
    assert rollout_of(stack, set_id, rollout_id)["state"] == "canary"
    assert stack.call("GET", f"/deployment-sets/{set_id}", "root").json()["generation"] == 1


def test_denied_writes_are_audited_with_the_users_own_subject(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 52)
    ed = as_user("ed")
    send(ed, "POST", f"/sets/{set_id}/rollouts/{rollout_id}/halt", body={}, if_match='"1"')
    adm = as_user("adm")
    rows = adm.get(f"/api/managed/audit?set_id={set_id}&result=denied&limit=50").json()["items"]
    assert any(row["actor"] == "ed" and row["action"] == "rollout.halt" for row in rows)


# --- nodes: a NACK halts, and the console never shows success; a real canary node converges -----------


def test_a_nacking_canary_halts_the_rollout_and_the_node_is_not_converged(stack: RealStack, as_user: Any) -> None:
    _, set_id = stack.fresh_set()
    register_node(stack, "canary-61", set_id, canary=True)
    node = scripted_node(stack, "canary-61")
    try:
        published = stack.publish(variant(61), 0, 0, set_id=set_id)
        rollout_id = published.json()["rollout"]["id"]
        nack(node, "canary-61", node.snapshot(), code="BAD_ROUTE", pointer="/spec/routes/0")
        wait_for(lambda: rollout_of(stack, set_id, rollout_id)["state"] == "halted", 30, "the rollout to halt")
        vera = as_user("vera")
        detail = vera.get(f"/api/managed/sets/{set_id}/rollouts/{rollout_id}").json()
        assert detail["state"] == "halted" and detail["halt_reason"][0]["code"] == "BAD_ROUTE"
        (item,) = vera.get(f"/api/managed/sets/{set_id}/nodes").json()["items"]
        assert item["converged"] is False and item["last_result"]["status"] == "nack"
        adm = as_user("adm")  # the halted rollout can still be force-promoted; the node that refused still refuses
        promoted = send(adm, "POST", f"/sets/{set_id}/rollouts/{rollout_id}/promote", body={}, if_match=etag(adm, f"/sets/{set_id}/rollouts/{rollout_id}"))
        assert promoted.status_code == 200 and promoted.json()["state"] == "promoted"
        (after,) = adm.get(f"/api/managed/sets/{set_id}/nodes").json()["items"]
        assert after["converged"] is False
    finally:
        node.close()


def test_a_real_canary_node_gets_the_revision_a_publisher_published_through_the_console(stack: RealStack, as_user: Any) -> None:
    _, set_id = stack.fresh_set()
    adm = as_user("adm")
    version = etag(adm, f"/sets/{set_id}/policy")
    assert send(adm, "PUT", f"/sets/{set_id}/policy", body={"canary_soak_seconds": 0, "max_stale_seconds": None}, if_match=version).status_code == 200
    register_node(stack, "canary-62", set_id, canary=True)
    node = RealNode(stack, "canary-62")
    try:
        ed, pub = as_user("ed"), as_user("pub")
        saved = send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": node_document(node, 62)}, if_match='"0"')
        assert saved.status_code == 200 and send(ed, "POST", f"/sets/{set_id}/draft/validate").json()["valid"] is True
        published = send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": saved.json()["version"]}, if_match='"0"')
        assert published.status_code == 201 and published.json()["rollout"]["state"] == "canary"
        rollout_id = published.json()["rollout"]["id"]
        wait_for(lambda: rollout_of(stack, set_id, rollout_id)["state"] == "promoted", 60, "the soak to end and the rollout to be promoted")
        (item,) = adm.get(f"/api/managed/sets/{set_id}/nodes").json()["items"]
        assert item["connected"] and item["converged"] is True and item["active"]["generation"] == 1
    finally:
        node.stop()
