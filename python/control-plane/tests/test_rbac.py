"""Roles (spec §4): claim mapping, overrides, effective role, and the role-assignment API."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from conftest import FakeIssuer, execute, insert_set, rows
from fastapi.testclient import TestClient
from oidc_issuer import SigningKey

from gateway_control.auth import Principal
from gateway_control.rbac import Caller, claim_values, mapped_role, max_role, meets
from gateway_control.store.sets import DeploymentSet

PAYMENTS = DeploymentSet(UUID(int=1), "payments", datetime.now(UTC))
ORDERS = DeploymentSet(UUID(int=2), "orders", datetime.now(UTC))
GLOBAL = {"gc-viewers": "viewer", "gc-editors": "editor", "gc-admins": "admin"}
SETS = {"payments": {"pay-publishers": "publisher"}}


def caller(values: tuple[str, ...], overrides: dict[UUID | None, str] | None = None) -> Caller:
    return Caller(Principal("https://idp.example", "alice", {}), values, overrides or {}, GLOBAL, SETS)


def test_rank_order() -> None:
    assert max_role(None, "viewer", "admin", "editor") == "admin"
    assert max_role() is None
    assert meets("publisher", "editor") and not meets("editor", "publisher") and not meets(None, "viewer")


@pytest.mark.parametrize(
    ("claims", "path", "expected"),
    [
        ({"groups": "gc-admins"}, ("groups",), ("gc-admins",)),
        ({"groups": ["a", "b"]}, ("groups",), ("a", "b")),
        ({"realm_access": {"roles": ["gc-editors"]}}, ("realm_access", "roles"), ("gc-editors",)),
        ({"a.b": {"c/d": "x"}}, ("a.b", "c/d"), ("x",)),
        ({}, ("groups",), ()),
        ({"realm_access": "flat"}, ("realm_access", "roles"), ()),
    ],
)
def test_claim_values(claims: dict[str, Any], path: tuple[str, ...], expected: tuple[str, ...]) -> None:
    assert claim_values(claims, path) == expected


@pytest.mark.parametrize("value", [7, {"x": 1}, ["ok", 3], None, True])
def test_other_claim_shapes_give_no_role_and_are_logged(value: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert claim_values({"groups": value}, ("groups",), request_id="r-1") == ()
    assert '"event":"role_claim_invalid"' in capsys.readouterr().err


def test_mapping_is_exact_and_takes_the_highest() -> None:
    assert mapped_role(("GC-ADMINS", "gc-viewers", "gc-editors"), GLOBAL) == "editor"
    assert mapped_role(("nothing",), GLOBAL) is None


def test_effective_role_is_the_maximum_of_all_sources() -> None:
    assert caller(("gc-viewers",)).role_on(PAYMENTS) == "viewer"
    assert caller(("gc-viewers", "pay-publishers")).role_on(PAYMENTS) == "publisher"
    assert caller(("gc-viewers", "pay-publishers")).role_on(ORDERS) == "viewer"
    assert caller((), {None: "editor"}).role_on(ORDERS) == "editor"
    assert caller((), {PAYMENTS.id: "admin"}).role_on(PAYMENTS) == "admin"
    assert caller((), {PAYMENTS.id: "admin"}).global_role() is None
    assert caller(()).role_on(PAYMENTS) is None


def test_an_override_raises_but_never_lowers() -> None:
    assert caller(("gc-viewers",), {None: "publisher"}).global_role() == "publisher"
    assert caller(("gc-admins",), {None: "viewer"}).global_role() == "admin"
    assert caller(("gc-admins",), {PAYMENTS.id: "viewer"}).role_on(PAYMENTS) == "admin"


def test_me_uses_a_nested_role_claim(make_client: Callable[..., TestClient], make_settings: Callable[..., Any], issuer: FakeIssuer, rsa_key: SigningKey) -> None:
    oidc = {"issuer": issuer.issuer, "audience": "gateway-control", "role_claim": ["realm_access", "roles"], "ca_file": str(issuer.ca_file)}
    client = make_client(settings=make_settings(oidc=oidc))
    token = issuer.token(rsa_key, "alice", realm_access={"roles": ["gc-publishers"]})
    assert client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"}).json()["global_role"] == "publisher"


def test_me_lists_every_set_with_the_role_on_it(client: TestClient, database: str, token_for: Callable[..., dict[str, str]]) -> None:
    payments = insert_set(database, "payments")
    orders = insert_set(database, "orders")
    body = client.get("/api/v1/me", headers=token_for("alice", "pay-editors")).json()
    assert body["global_role"] is None
    assert body["set_roles"] == [
        {"set_id": orders, "name": "orders", "role": None},
        {"set_id": payments, "name": "payments", "role": "editor"},
    ]


def test_database_overrides_apply_on_the_next_request(client: TestClient, database: str, token_for: Callable[..., dict[str, str]]) -> None:
    headers = token_for("bob", "gc-viewers")
    assert client.get("/api/v1/me", headers=headers).json()["global_role"] == "viewer"
    execute(database, "INSERT INTO role_assignments (subject, set_id, role, granted_by) VALUES ('bob', NULL, 'publisher', 'root')")
    assert client.get("/api/v1/me", headers=headers).json()["global_role"] == "publisher"


# --- deployment sets and the role-assignment API -------------------------------------------------


def audit_rows(database: str, action: str) -> list[tuple[Any, ...]]:
    return rows(database, "SELECT actor, role, set_id, result, details FROM audit_log WHERE action = %s ORDER BY id", (action,))


def test_an_admin_creates_a_set(client: TestClient, database: str, token_for: Callable[..., dict[str, str]]) -> None:
    response = client.post("/api/v1/deployment-sets", json={"name": "payments"}, headers=token_for("root", "gc-admins"))
    assert response.status_code == 201
    body = response.json()
    assert response.headers["Location"] == f"/api/v1/deployment-sets/{body['id']}"
    assert {k: body[k] for k in ("name", "generation", "draft_version")} == {"name": "payments", "generation": 0, "draft_version": 0}
    assert client.get(response.headers["Location"], headers=token_for("root", "gc-admins")).json() == body
    [(actor, role, set_id, result, details)] = audit_rows(database, "deployment_set.create")
    assert (actor, role, str(set_id), result, details) == ("root", "admin", body["id"], "ok", {"name": "payments"})


def test_only_a_global_admin_creates_sets(client: TestClient, database: str, token_for: Callable[..., dict[str, str]]) -> None:
    for groups in (("gc-publishers",), ("pay-admins",), ()):
        response = client.post("/api/v1/deployment-sets", json={"name": "payments"}, headers=token_for("eve", *groups))
        assert (response.status_code, response.json()["code"], response.json()["required_role"]) == (403, "forbidden", "admin")
    assert [r[3] for r in audit_rows(database, "deployment_set.create")] == ["denied"] * 3


def test_set_names_are_unique_and_validated(client: TestClient, database: str, token_for: Callable[..., dict[str, str]]) -> None:
    admin = token_for("root", "gc-admins")
    assert client.post("/api/v1/deployment-sets", json={"name": "payments"}, headers=admin).status_code == 201
    duplicate = client.post("/api/v1/deployment-sets", json={"name": "payments"}, headers=admin)
    assert (duplicate.status_code, duplicate.json()["code"]) == (409, "deployment_set_exists")
    assert [(r[2], r[3]) for r in audit_rows(database, "deployment_set.create")][-1] == (None, "conflict")
    bad = client.post("/api/v1/deployment-sets", json={"name": "Payments!"}, headers=admin)
    assert (bad.status_code, bad.json()["code"], bad.json()["errors"][0]["pointer"]) == (422, "request_invalid", "/name")
    extra = client.post("/api/v1/deployment-sets", json={"name": "orders", "owner": "x"}, headers=admin)
    assert (extra.status_code, extra.json()["errors"][0]["pointer"]) == (422, "/owner")
    plain = client.post("/api/v1/deployment-sets", content=b'{"name":"orders"}', headers={**admin, "Content-Type": "text/plain"})
    assert (plain.status_code, plain.json()["code"]) == (415, "unsupported_media_type")


def test_set_lists_show_only_visible_sets(client: TestClient, token_for: Callable[..., dict[str, str]]) -> None:
    admin = token_for("root", "gc-admins")
    for name in ("payments", "orders"):
        client.post("/api/v1/deployment-sets", json={"name": name}, headers=admin)
    names = lambda headers: [s["name"] for s in client.get("/api/v1/deployment-sets", headers=headers).json()["items"]]  # noqa: E731
    assert names(token_for("v", "gc-viewers")) == ["orders", "payments"]
    assert names(token_for("p", "pay-viewers")) == ["payments"]
    assert names(token_for("n")) == []


def test_unknown_sets_are_404_before_403(client: TestClient, token_for: Callable[..., dict[str, str]]) -> None:
    nobody = token_for("n")
    for set_id in ("00000000-0000-4000-8000-000000000000", "not-a-uuid"):
        response = client.get(f"/api/v1/deployment-sets/{set_id}", headers=nobody)
        assert (response.status_code, response.json()["code"]) == (404, "deployment_set_not_found")
    set_id = client.post("/api/v1/deployment-sets", json={"name": "payments"}, headers=token_for("root", "gc-admins")).json()["id"]
    response = client.get(f"/api/v1/deployment-sets/{set_id}", headers=nobody)
    assert (response.status_code, response.json()["required_role"]) == (403, "viewer")


def put_role(client: TestClient, headers: dict[str, str], subject: str, set_id: str | None, role: str) -> Any:
    return client.put("/api/v1/role-assignments", json={"subject": subject, "set_id": set_id, "role": role}, headers=headers)


def test_a_global_admin_manages_overrides_and_every_change_is_audited(client: TestClient, database: str, token_for: Callable[..., dict[str, str]]) -> None:
    admin = token_for("root", "gc-admins")
    bob = token_for("bob", "gc-viewers")
    first = put_role(client, admin, "bob", None, "publisher")
    assert first.status_code == 200
    assert {k: first.json()[k] for k in ("subject", "set_id", "role", "granted_by")} == {"subject": "bob", "set_id": None, "role": "publisher", "granted_by": "root"}
    assert client.get("/api/v1/me", headers=bob).json()["global_role"] == "publisher"
    assert put_role(client, admin, "bob", None, "editor").status_code == 200
    assert client.get("/api/v1/me", headers=bob).json()["global_role"] == "editor"
    listed = client.get("/api/v1/role-assignments", headers=admin).json()["items"]
    assert [(i["subject"], i["role"]) for i in listed] == [("bob", "editor")]
    assert client.delete("/api/v1/role-assignments", params={"subject": "bob"}, headers=admin).status_code == 204
    assert client.get("/api/v1/me", headers=bob).json()["global_role"] == "viewer"
    missing = client.delete("/api/v1/role-assignments", params={"subject": "bob"}, headers=admin)
    assert (missing.status_code, missing.json()["code"]) == (404, "role_assignment_not_found")
    puts = audit_rows(database, "role_assignment.put")
    assert [(r[0], r[1], r[3], r[4]) for r in puts] == [
        ("root", "admin", "ok", {"subject": "bob", "role": "publisher"}),
        ("root", "admin", "ok", {"subject": "bob", "role": "editor", "previous_role": "publisher"}),
    ]
    assert [(r[3], r[4]) for r in audit_rows(database, "role_assignment.delete")] == [("ok", {"subject": "bob", "previous_role": "editor"})]


def test_an_override_cannot_lower_an_idp_role(client: TestClient, token_for: Callable[..., dict[str, str]]) -> None:
    admin = token_for("root", "gc-admins")
    assert put_role(client, admin, "root", None, "viewer").status_code == 200
    assert client.get("/api/v1/me", headers=admin).json()["global_role"] == "admin"


def test_only_admins_change_overrides(client: TestClient, database: str, token_for: Callable[..., dict[str, str]]) -> None:
    admin = token_for("root", "gc-admins")
    payments = create_named(client, admin, "payments")
    orders = create_named(client, admin, "orders")
    set_admin = token_for("pam", "pay-admins")
    publisher = token_for("pub", "gc-publishers")
    assert put_role(client, set_admin, "bob", payments, "editor").status_code == 200
    for headers, set_id in ((set_admin, None), (set_admin, orders), (publisher, payments), (publisher, None)):
        response = put_role(client, headers, "bob", set_id, "admin")
        assert (response.status_code, response.json()["required_role"]) == (403, "admin")
    assert client.delete("/api/v1/role-assignments", params={"subject": "bob", "set_id": payments}, headers=publisher).status_code == 403
    denied = [r for r in audit_rows(database, "role_assignment.put") if r[3] == "denied"]
    assert len(denied) == 4
    assert [r[3] for r in audit_rows(database, "role_assignment.delete")] == ["denied"]
    assert put_role(client, admin, "bob", "00000000-0000-4000-8000-000000000000", "viewer").status_code == 404


def test_role_assignment_lists_are_scoped_to_where_the_caller_is_admin(client: TestClient, token_for: Callable[..., dict[str, str]]) -> None:
    admin = token_for("root", "gc-admins")
    payments = create_named(client, admin, "payments")
    orders = create_named(client, admin, "orders")
    put_role(client, admin, "bob", None, "viewer")
    put_role(client, admin, "bob", payments, "editor")
    put_role(client, admin, "bob", orders, "editor")
    seen = lambda headers: sorted((i["set_id"] or "") for i in client.get("/api/v1/role-assignments", headers=headers).json()["items"])  # noqa: E731
    assert seen(admin) == sorted(["", payments, orders])
    assert seen(token_for("pam", "pay-admins")) == [payments]
    assert client.get("/api/v1/role-assignments", headers=token_for("v", "gc-viewers")).status_code == 403
    filtered = client.get("/api/v1/role-assignments", params={"set_id": orders}, headers=admin).json()["items"]
    assert [i["set_id"] for i in filtered] == [orders]


def create_named(client: TestClient, admin: dict[str, str], name: str) -> str:
    return client.post("/api/v1/deployment-sets", json={"name": name}, headers=admin).json()["id"]
