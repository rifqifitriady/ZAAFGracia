"""The set policy (C3 spec §7.1): GET for viewers, PUT for admins of the set with If-Match, bounds
with pointers, and the audit row."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from conftest import create_set, rows
from fastapi.testclient import TestClient

from gateway_control.audit import clean_details

Headers = Callable[..., dict[str, str]]


@pytest.fixture
def admin(token_for: Headers) -> dict[str, str]:
    return token_for("root", "gc-admins")


@pytest.fixture
def payments(client: TestClient, admin: dict[str, str]) -> str:
    return create_set(client, admin, "payments")


def put_policy(client: TestClient, headers: dict[str, str], set_id: str, body: Any, version: int | None = 0) -> Any:
    extra = {} if version is None else {"If-Match": f'"{version}"'}
    return client.put(f"/api/v1/deployment-sets/{set_id}/policy", json=body, headers={**headers, **extra})


def test_a_new_set_has_the_default_policy_for_its_viewers(client: TestClient, payments: str, token_for: Headers) -> None:
    response = client.get(f"/api/v1/deployment-sets/{payments}/policy", headers=token_for("v", "pay-viewers"))
    assert response.status_code == 200
    assert response.headers["ETag"] == '"0"'
    body = response.json()
    assert {k: body[k] for k in ("set_id", "canary_soak_seconds", "max_stale_seconds", "version", "updated_by")} == {
        "set_id": payments, "canary_soak_seconds": 300, "max_stale_seconds": None, "version": 0, "updated_by": None,
    }
    assert body["updated_at"].endswith("Z")
    assert client.get(f"/api/v1/deployment-sets/{payments}/policy", headers=token_for("nobody")).status_code == 403


def test_an_admin_of_the_set_updates_it_with_if_match(client: TestClient, database: str, payments: str, token_for: Headers) -> None:
    pam = token_for("pam", "pay-admins")
    updated = put_policy(client, pam, payments, {"canary_soak_seconds": 5, "max_stale_seconds": 1800})
    assert updated.status_code == 200, updated.text
    assert updated.headers["ETag"] == '"1"'
    assert {k: updated.json()[k] for k in ("canary_soak_seconds", "max_stale_seconds", "version", "updated_by")} == {
        "canary_soak_seconds": 5, "max_stale_seconds": 1800, "version": 1, "updated_by": "pam",
    }
    assert client.get(f"/api/v1/deployment-sets/{payments}/policy", headers=pam).json() == updated.json()
    cleared = put_policy(client, pam, payments, {"canary_soak_seconds": 0, "max_stale_seconds": None}, version=1)
    assert (cleared.status_code, cleared.json()["max_stale_seconds"], cleared.json()["version"]) == (200, None, 2)
    assert rows(database, "SELECT actor, role, result, details FROM audit_log WHERE action = 'deployment_set.policy_update' ORDER BY id") == [
        ("pam", "admin", "ok", {"canary_soak_seconds": 5, "max_stale_seconds": 1800}),
        ("pam", "admin", "ok", {"canary_soak_seconds": 0}),
    ]


def test_preconditions_and_roles(client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers) -> None:
    body = {"canary_soak_seconds": 5, "max_stale_seconds": None}
    missing = put_policy(client, admin, payments, body, version=None)
    assert (missing.status_code, missing.json()["code"]) == (428, "precondition_required")
    stale = put_policy(client, admin, payments, body, version=7)
    assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "version_conflict", '"0"')
    denied = put_policy(client, token_for("pub", "gc-publishers"), payments, body)
    assert (denied.status_code, denied.json()["code"], denied.json()["required_role"]) == (403, "forbidden", "admin")
    assert rows(database, "SELECT actor, result, details->>'problem_code' FROM audit_log WHERE action = 'deployment_set.policy_update' ORDER BY id") == [
        ("root", "conflict", "precondition_required"), ("root", "conflict", "version_conflict"), ("pub", "denied", "forbidden"),
    ]
    assert client.get(f"/api/v1/deployment-sets/{payments}/policy", headers=admin).json()["version"] == 0


@pytest.mark.parametrize(
    ("body", "pointer"),
    [
        ({"canary_soak_seconds": -1, "max_stale_seconds": None}, "/canary_soak_seconds"),
        ({"canary_soak_seconds": 86401, "max_stale_seconds": None}, "/canary_soak_seconds"),
        ({"canary_soak_seconds": 1.0, "max_stale_seconds": None}, "/canary_soak_seconds"),
        ({"canary_soak_seconds": 5, "max_stale_seconds": 1799}, "/max_stale_seconds"),
        ({"canary_soak_seconds": 5, "max_stale_seconds": 31536001}, "/max_stale_seconds"),
        ({"canary_soak_seconds": 5, "max_stale_seconds": "1800"}, "/max_stale_seconds"),
        ({"canary_soak_seconds": 5}, "/max_stale_seconds"),
        ({"max_stale_seconds": None}, "/canary_soak_seconds"),
        ({"canary_soak_seconds": 5, "max_stale_seconds": None, "extra": 1}, "/extra"),
    ],
)
def test_out_of_range_values_are_422_with_a_pointer(client: TestClient, payments: str, admin: dict[str, str], body: dict[str, Any], pointer: str) -> None:
    response = put_policy(client, admin, payments, body)
    assert (response.status_code, response.json()["code"]) == (422, "request_invalid")
    assert [e["pointer"] for e in response.json()["errors"]] == [pointer]


def test_the_bounds_themselves_are_accepted(client: TestClient, payments: str, admin: dict[str, str]) -> None:
    for version, body in enumerate(({"canary_soak_seconds": 0, "max_stale_seconds": 1800}, {"canary_soak_seconds": 86400, "max_stale_seconds": 31536000})):
        assert put_policy(client, admin, payments, body, version=version).status_code == 200


def test_unknown_sets_and_the_audit_keys(client: TestClient, admin: dict[str, str]) -> None:
    unknown = client.get("/api/v1/deployment-sets/00000000-0000-0000-0000-000000000000/policy", headers=admin)
    assert (unknown.status_code, unknown.json()["code"]) == (404, "deployment_set_not_found")
    c3 = {"rollout_id": "r", "rollout_mode": "canary", "superseded_rollout_id": "s", "rollback_of": 1, "reset_draft": False, "forced": True,
          "automatic": True, "state": "halted", "previous_state": "canary", "canary": True, "canary_soak_seconds": 5, "max_stale_seconds": 1800}
    assert clean_details(c3) == c3
