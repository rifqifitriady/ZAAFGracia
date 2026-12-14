"""The audit log (spec §9): allow-listed details, visibility of GET /audit, filters and paging."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from conftest import create_set
from fastapi.testclient import TestClient

from gateway_control.audit import clean_details, result_for


def test_details_are_an_allow_list() -> None:
    assert clean_details({"name": "payments", "valid": None}) == {"name": "payments"}
    with pytest.raises(ValueError, match="audit detail not allowed: document"):
        clean_details({"document": {"a": 1}})
    codes = [f"E{i % 25}" for i in range(100)]
    assert clean_details({"error_codes": codes})["error_codes"] == [f"E{i}" for i in range(20)]


@pytest.mark.parametrize(
    ("status", "result"), [(200, "ok"), (201, "ok"), (204, "ok"), (403, "denied"), (409, "conflict"), (412, "conflict"),
                           (428, "conflict"), (500, "error"), (502, "error"), (503, "error"), (504, "error")]
)
def test_results_by_status(status: int, result: str) -> None:
    assert result_for(status) == result


def test_audit_visibility(client: TestClient, token_for: Callable[..., dict[str, str]]) -> None:
    admin = token_for("root", "gc-admins")
    payments = create_set(client, admin, "payments")
    orders = create_set(client, admin, "orders")
    client.post("/api/v1/deployment-sets", json={"name": "x"}, headers=token_for("eve"))  # denied, set_id NULL

    def sets_seen(headers: dict[str, str]) -> list[str | None]:
        return [row["set_id"] for row in client.get("/api/v1/audit", headers=headers).json()["items"]]

    assert sets_seen(token_for("v", "gc-viewers")) == [None, orders, payments]
    assert sets_seen(token_for("p", "pay-viewers")) == [payments]
    response = client.get("/api/v1/audit", headers=token_for("n"))
    assert (response.status_code, response.json()["required_role"]) == (403, "viewer")


def test_audit_filters_and_paging(client: TestClient, token_for: Callable[..., dict[str, str]]) -> None:
    admin = token_for("root", "gc-admins")
    ids = [create_set(client, admin, f"set-{i}") for i in range(5)]
    client.post("/api/v1/deployment-sets", json={"name": "y"}, headers=token_for("eve"))

    def query(**params: Any) -> dict[str, Any]:
        return client.get("/api/v1/audit", params=params, headers=admin).json()

    assert [r["actor"] for r in query(result="denied")["items"]] == ["eve"]
    assert len(query(actor="root", action="deployment_set.create")["items"]) == 5
    assert [r["set_id"] for r in query(set_id=ids[2])["items"]] == [ids[2]]
    first = query(limit=2)
    assert len(first["items"]) == 2 and first["next_before"] == first["items"][-1]["id"]
    second = query(limit=2, before=first["next_before"])
    assert all(r["id"] < first["next_before"] for r in second["items"])
    row = query(limit=1)["items"][0]
    assert set(row) == {"id", "ts", "actor", "role", "action", "set_id", "result", "request_id", "details"}
    assert client.get("/api/v1/audit", params={"limit": 201}, headers=admin).status_code == 422
