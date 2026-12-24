"""The console server against the real control plane (spec §18): PostgreSQL 17, the real
`gateway_control`, the real `gatewayd` validator and the fake IdP. Runs only when
ZAAF_MANAGED_REAL=1 (it needs PostgreSQL 17 and a gatewayd binary); with the flag set, a missing
dependency is a failure, never a skip."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("ZAAF_MANAGED_REAL") != "1", reason="set ZAAF_MANAGED_REAL=1 to run against the real control plane")

if os.environ.get("ZAAF_MANAGED_REAL") == "1":
    from fake_idp import CLIENT_ID, FakeIdp, SigningKey
    from fastapi.testclient import TestClient
    from pki import TestCa
    from real_stack import SCRATCH_SETS, SET_NAME, PgServer, RealStack, postgres_17, real_stack, variant

    from zaaf_console_managed.app import create_app
    from zaaf_console_managed.settings import parse_settings

ORIGIN = "https://console.example.com"
LAST_SET = SCRATCH_SETS[-1] if os.environ.get("ZAAF_MANAGED_REAL") == "1" else ""  # kept back by `fresh_set` for the set-creation test


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture(scope="module")
def stack(pg: PgServer, tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealStack]:
    directory = tmp_path_factory.mktemp("real")
    idp = FakeIdp(TestCa(directory), SigningKey("rsa-1", "RS256"))
    try:
        with real_stack(directory, idp, pg=pg) as running:
            yield running
    finally:
        idp.stop()


def console_for(stack: RealStack, static_dir: Path, sub: str, **claims: Any) -> TestClient:
    settings = parse_settings({
        "public_origin": ORIGIN, "control_plane": {"url": stack.url}, "static_dir": str(static_dir),
        "oidc": {"issuer": stack.idp.issuer, "client_id": CLIENT_ID, "ca_file": str(stack.idp.ca_file)},
    })
    client = TestClient(create_app(settings), base_url=ORIGIN)
    client.__enter__()
    login = client.get("/auth/login", follow_redirects=False)
    callback = stack.idp.authorize(login.headers["location"], sub=sub, **claims)
    assert client.get("/auth/callback", params=callback, follow_redirects=False).headers["location"] == "/"
    return client


@pytest.fixture
def as_user(stack: RealStack, static_dir: Path) -> Iterator[Any]:
    clients: list[TestClient] = []

    def make(sub: str, **claims: Any) -> TestClient:
        clients.append(console_for(stack, static_dir, sub, **claims))
        return clients[-1]

    yield make
    for client in clients:
        client.__exit__(None, None, None)


def test_a_viewer_reads_the_set_its_revisions_and_the_audit_trail(stack: RealStack, as_user: Any) -> None:
    client = as_user("vera")
    me = client.get("/api/managed/me").json()
    assert me["subject"] == "vera"  # the control plane saw the user's own token
    assert {"set_id": stack.set_id, "name": SET_NAME, "role": "viewer"} in me["set_roles"]

    sets = client.get("/api/managed/sets").json()["items"]
    assert [(s["name"], s["generation"]) for s in sets if s["name"] == SET_NAME] == [(SET_NAME, 2)]
    assert client.get(f"/api/managed/sets/{stack.set_id}").json()["id"] == stack.set_id

    revisions = client.get(f"/api/managed/sets/{stack.set_id}/revisions")
    assert revisions.status_code == 200 and revisions.headers["etag"] == '"2"'
    assert [r["generation"] for r in revisions.json()["items"]] == [2, 1]
    paged = client.get(f"/api/managed/sets/{stack.set_id}/revisions?limit=1").json()
    assert len(paged["items"]) == 1 and paged["next_before"] == 2
    revision = client.get(f"/api/managed/sets/{stack.set_id}/revisions/1").json()
    assert revision["document"]["metadata"]["name"] == "variant-1" and revision["published_by"] == "pub"

    audit = client.get(f"/api/managed/audit?set_id={stack.set_id}&action=revision.publish").json()
    assert [row["actor"] for row in audit["items"]] == ["pub", "pub"] and all(row["result"] == "ok" for row in audit["items"])
    nodes = client.get(f"/api/managed/sets/{stack.set_id}/nodes").json()
    assert nodes["items"] == [] and nodes["desired"]["generation"] == 2


def test_the_control_planes_refusals_pass_through_and_keep_the_session(stack: RealStack, as_user: Any) -> None:
    client = as_user("nobody")
    assert client.get("/api/managed/sets").json() == {"items": []}
    denied = client.get("/api/managed/audit")  # a caller with no role anywhere: 403 (spec X14)
    assert denied.status_code == 403 and denied.json()["code"] == "forbidden"
    assert denied.json()["request_id"] != denied.headers["x-console-request-id"]  # the control plane's own id is kept
    blocked = client.get(f"/api/managed/sets/{stack.set_id}/revisions")
    assert blocked.status_code == 403 and blocked.json()["code"] == "forbidden"
    assert client.get("/api/auth/session").status_code == 200
    assert client.get(f"/api/managed/sets/{stack.set_id}/revisions/99").json()["code"] == "forbidden"


def test_a_missing_revision_and_the_etag_come_from_the_control_plane(stack: RealStack, as_user: Any) -> None:
    client = as_user("vera")
    missing = client.get(f"/api/managed/sets/{stack.set_id}/revisions/99")
    assert missing.status_code == 404 and missing.json()["code"] == "revision_not_found"
    unknown_set = client.get("/api/managed/sets/00000000-0000-4000-8000-000000000000")
    assert unknown_set.status_code in (403, 404) and "code" in unknown_set.json()


def test_every_role_sees_the_same_read_surface(stack: RealStack, as_user: Any) -> None:
    for sub in ("vera", "ed", "pub", "adm", "root"):
        client = as_user(sub)
        for path in ("/me", "/sets", f"/sets/{stack.set_id}", f"/sets/{stack.set_id}/revisions", f"/sets/{stack.set_id}/revisions/2",
                     f"/sets/{stack.set_id}/nodes", "/audit"):
            response = client.get("/api/managed" + path)
            assert response.status_code == 200, (sub, path, response.text)


def send(client: TestClient, method: str, path: str, *, body: Any = None, if_match: str | None = None) -> Any:
    """A mutation as the SPA sends it: the console header, the session's CSRF token, the exact Origin and a JSON body."""
    token = client.get("/api/auth/session").json()["csrf_token"]
    headers = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "X-CSRF-Token": token, "Content-Type": "application/json"}
    if if_match is not None:
        headers["If-Match"] = if_match
    return client.request(method, "/api/managed" + path, content=json.dumps({} if body is None else body), headers=headers)


def test_an_editor_edits_validates_and_a_publisher_publishes_through_the_console(stack: RealStack, as_user: Any) -> None:
    name, set_id = stack.fresh_set()
    ed, pub = as_user("ed"), as_user("pub")
    empty = ed.get(f"/api/managed/sets/{set_id}/draft")
    assert empty.status_code == 200 and empty.headers["etag"] == '"0"'
    assert empty.json()["document"] is None and empty.json()["content_sha256"] is None and empty.json()["validation"] is None

    saved = send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(7)}, if_match='"0"')
    assert saved.status_code == 200 and saved.headers["etag"] == '"1"'
    assert saved.json()["version"] == 1 and saved.json()["updated_by"] == "ed" and len(saved.json()["content_sha256"]) == 64

    stale = send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(8)}, if_match='"0"')
    assert stale.status_code == 412 and stale.json()["code"] == "version_conflict" and stale.headers["etag"] == '"1"'
    assert send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(8)}).status_code == 428  # If-Match is required

    checked = send(ed, "POST", f"/sets/{set_id}/draft/validate", if_match='"1"')
    assert checked.status_code == 200
    verdict = checked.json()
    assert verdict["valid"] is True and verdict["draft_version"] == 1 and verdict["validation_scope"] == "static"
    assert verdict["content_sha256"] == saved.json()["content_sha256"] and verdict["errors"] == []
    again = ed.get(f"/api/managed/sets/{set_id}/draft").json()
    assert again["validation"]["valid"] is True and again["content_sha256"] == verdict["content_sha256"]  # the hash rule: stored for this content

    assert send(ed, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"0"').status_code == 403  # an editor cannot publish
    published = send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"0"')
    assert published.status_code == 201 and published.headers["etag"] == '"1"'
    body = published.json()
    assert body["generation"] == 1 and body["published_by"] == "pub" and body["content_sha256"] == verdict["content_sha256"]
    # No node is registered in a scratch set, so the cohort is empty and the control plane rolls out at once (plan.py):
    # mode "immediate", state "promoted", though the console asked for the default canary.
    assert body["rollout"]["mode"] == "immediate" and body["rollout"]["state"] == "promoted" and body["rollout"]["cohort_size"] == 0
    assert {"cohort_size", "soak_seconds"} <= set(body["rollout"])

    rows = pub.get(f"/api/managed/audit?set_id={set_id}&limit=50").json()["items"]
    actors = {(row["action"], row["actor"]) for row in rows}
    assert {("draft.update", "ed"), ("draft.validate", "ed"), ("revision.publish", "pub")} <= actors  # the user's own sub, never a service identity


def test_the_conflicts_of_publish_are_the_codes_the_console_maps(stack: RealStack, as_user: Any) -> None:
    name, set_id = stack.fresh_set()
    ed, pub = as_user("ed"), as_user("pub")
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 0}, if_match='"0"').json()["code"] == "draft_empty"
    send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(1)}, if_match='"0"')
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"0"').json()["code"] == "not_validated"
    send(ed, "POST", f"/sets/{set_id}/draft/validate")
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 0}, if_match='"0"').json()["code"] == "version_conflict"
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}).json()["code"] == "precondition_required"
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match="W/\"0\"").json()["code"] == "if_match_invalid"
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"3"').json()["code"] == "generation_conflict"
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"0"').status_code == 201
    equal = send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"1"')
    assert equal.status_code == 409 and equal.json()["code"] == "no_changes"  # the same content as generation 1

    invalid = {**variant(2), "spec": {"nonsense": True}}
    assert send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": invalid}, if_match='"1"').status_code == 200
    bad = send(ed, "POST", f"/sets/{set_id}/draft/validate").json()
    assert bad["valid"] is False and bad["errors"] and {"code", "pointer", "message"} <= set(bad["errors"][0])
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 2}, if_match='"1"').json()["code"] == "not_validated"
    assert send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": 5}, if_match='"2"').json()["code"] == "request_invalid"


def test_set_creation_is_for_the_global_admin_and_a_name_is_taken_once(stack: RealStack, as_user: Any) -> None:
    root, adm, pub = as_user("root"), as_user("adm"), as_user("pub")
    for client in (adm, pub):  # an admin of one set is not a global admin
        refused = send(client, "POST", "/sets", body={"name": LAST_SET})
        assert refused.status_code == 403 and refused.json()["code"] == "forbidden" and refused.json()["required_role"] == "admin"
    made = send(root, "POST", "/sets", body={"name": LAST_SET})
    assert made.status_code == 201 and made.json()["name"] == LAST_SET and made.json()["generation"] == 0 and made.json()["draft_version"] == 0
    assert "location" not in made.headers
    assert send(root, "POST", "/sets", body={"name": LAST_SET}).json()["code"] == "deployment_set_exists"
    assert send(root, "POST", "/sets", body={"name": "Not Valid"}).status_code == 422
    newest = root.get("/api/managed/audit?action=deployment_set.create").json()["items"][0]
    assert (newest["action"], newest["actor"]) == ("deployment_set.create", "root")


def test_the_role_matrix_of_the_five_new_calls_is_the_control_planes_and_is_shown_as_is(stack: RealStack, as_user: Any) -> None:
    name, set_id = stack.fresh_set()
    ed = as_user("ed")
    assert send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(3)}, if_match='"0"').status_code == 200
    ed_validate = send(ed, "POST", f"/sets/{set_id}/draft/validate")
    assert ed_validate.status_code == 200
    # who may do what: (user, route) -> expected status
    expected = {
        ("vera", "draft_get"): 403, ("vera", "draft_put"): 403, ("vera", "validate"): 403, ("vera", "publish"): 403, ("vera", "create"): 403,
        ("ed", "draft_get"): 200, ("ed", "draft_put"): 200, ("ed", "validate"): 200, ("ed", "publish"): 403, ("ed", "create"): 403,
        ("pub", "draft_get"): 200, ("pub", "draft_put"): 200, ("pub", "validate"): 200, ("pub", "publish"): 201, ("pub", "create"): 403,
        ("adm", "draft_get"): 200, ("adm", "publish"): 412, ("adm", "create"): 403,  # 412: pub already moved the generation to 1
        ("root", "draft_get"): 200, ("root", "publish"): 412, ("root", "create"): 409,  # 409: the name exists
        ("nobody", "draft_get"): 403, ("nobody", "publish"): 403, ("nobody", "create"): 403,
    }
    # the role the control plane names in a 403 is the route's own, whoever asks
    needed = {"draft_get": "editor", "draft_put": "editor", "validate": "editor", "publish": "publisher", "create": "admin"}
    version = 1
    results: dict[tuple[str, str], int] = {}
    for sub in ("vera", "ed", "pub", "adm", "root", "nobody"):
        client = as_user(sub)
        calls = {
            "draft_get": lambda: client.get(f"/api/managed/sets/{set_id}/draft"),
            "draft_put": lambda: send(client, "PUT", f"/sets/{set_id}/draft", body={"document": variant(3)}, if_match=f'"{version}"'),
            "validate": lambda: send(client, "POST", f"/sets/{set_id}/draft/validate"),
            "publish": lambda: send(client, "POST", f"/sets/{set_id}/publish", body={"draft_version": version}, if_match='"0"'),
            "create": lambda: send(client, "POST", "/sets", body={"name": name}),
        }
        for key in ("draft_get", "draft_put", "validate", "publish", "create"):
            if (sub, key) not in expected:
                continue
            response = calls[key]()
            results[(sub, key)] = response.status_code
            if response.status_code == 200 and key == "draft_put":
                version = response.json()["version"]
            if response.status_code == 403:  # a 403 of the control plane is passed on whole, and never ends the session
                assert response.json()["code"] == "forbidden" and response.json()["required_role"] == needed[key], (sub, key, response.json())
            assert client.get("/api/auth/session").status_code == 200, (sub, key)
    assert results == expected


def test_an_immediate_publish_without_a_recent_step_up_is_refused_by_the_console_and_leaves_no_audit_row(stack: RealStack, as_user: Any) -> None:
    name, set_id = stack.fresh_set()
    # `adm` signed in on an identity provider session that was made an hour ago: that sign-in does not count as a step-up.
    ed, adm = as_user("ed"), as_user("adm", auth_time=int(time.time()) - 3600)
    send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(4)}, if_match='"0"')
    send(ed, "POST", f"/sets/{set_id}/draft/validate")
    before = adm.get(f"/api/managed/audit?set_id={set_id}&limit=200").json()["items"]
    refused = send(adm, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1, "rollout": {"mode": "immediate"}}, if_match='"0"')
    assert refused.status_code == 403 and refused.json()["code"] == "step_up_required"
    assert adm.get(f"/api/managed/audit?set_id={set_id}&limit=200").json()["items"] == before  # it never reached the control plane
    assert adm.get(f"/api/managed/sets/{set_id}").json()["generation"] == 0


def test_a_viewer_cannot_read_the_draft_and_the_session_stays(stack: RealStack, as_user: Any) -> None:
    client = as_user("vera")
    denied = client.get(f"/api/managed/sets/{stack.set_id}/draft")
    assert denied.status_code == 403 and denied.json()["required_role"] == "editor"
    assert client.get("/api/managed/me").status_code == 200
