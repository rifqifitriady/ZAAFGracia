"""Roles (spec §4): claim mapping, overrides, effective role, and the role-assignment API."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from conftest import FakeIssuer, execute, insert_set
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
