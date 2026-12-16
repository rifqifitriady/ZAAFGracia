"""The console server against the real control plane (spec §18): PostgreSQL 17, the real
`gateway_control`, the real `gatewayd` validator and the fake IdP. Runs only when
ZAAF_MANAGED_REAL=1 (it needs PostgreSQL 17 and a gatewayd binary); with the flag set, a missing
dependency is a failure, never a skip."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("ZAAF_MANAGED_REAL") != "1", reason="set ZAAF_MANAGED_REAL=1 to run against the real control plane")

if os.environ.get("ZAAF_MANAGED_REAL") == "1":
    from fake_idp import CLIENT_ID, FakeIdp, SigningKey
    from fastapi.testclient import TestClient
    from pki import TestCa
    from real_stack import SET_NAME, PgServer, RealStack, postgres_17, real_stack

    from zaaf_console_managed.app import create_app
    from zaaf_console_managed.settings import parse_settings

ORIGIN = "https://console.example.com"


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


def console_for(stack: RealStack, static_dir: Path, sub: str) -> TestClient:
    settings = parse_settings({
        "public_origin": ORIGIN, "control_plane": {"url": stack.url}, "static_dir": str(static_dir),
        "oidc": {"issuer": stack.idp.issuer, "client_id": CLIENT_ID, "ca_file": str(stack.idp.ca_file)},
    })
    client = TestClient(create_app(settings), base_url=ORIGIN)
    client.__enter__()
    login = client.get("/auth/login", follow_redirects=False)
    callback = stack.idp.authorize(login.headers["location"], sub=sub)
    assert client.get("/auth/callback", params=callback, follow_redirects=False).headers["location"] == "/"
    return client


@pytest.fixture
def as_user(stack: RealStack, static_dir: Path) -> Iterator[Any]:
    clients: list[TestClient] = []

    def make(sub: str) -> TestClient:
        clients.append(console_for(stack, static_dir, sub))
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
    assert [(s["name"], s["generation"]) for s in sets] == [(SET_NAME, 2)]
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
