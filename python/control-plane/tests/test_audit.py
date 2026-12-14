"""The audit log (spec §9): allow-listed details, visibility of GET /audit, filters and paging."""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from conftest import create_set, example_document, publish, put_draft, rows, validate
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from gateway_control.audit import AuditEntry, clean_details, record, result_for
from gateway_control.store import audit as audit_store
from gateway_control.store.pool import Database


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


@pytest.mark.parametrize("param", ["action", "actor", "result"])
@pytest.mark.parametrize("value", ["a\x00b", "a\x1fb", "a\x7fb"])
def test_control_characters_in_audit_filters_are_422(client: TestClient, token_for: Callable[..., dict[str, str]], param: str, value: str) -> None:
    response = client.get("/api/v1/audit", params={param: value}, headers=token_for("root", "gc-admins"))
    assert (response.status_code, response.json()["code"]) == (422, "request_invalid")
    assert param in response.json()["errors"][0]["message"]


@pytest.mark.parametrize("before", ["9223372036854775808", "99999999999999999999999"])
def test_an_audit_cursor_past_bigint_is_422(client: TestClient, token_for: Callable[..., dict[str, str]], before: str) -> None:
    response = client.get("/api/v1/audit", params={"before": before}, headers=token_for("root", "gc-admins"))
    assert (response.status_code, response.json()["code"]) == (422, "request_invalid")
    assert client.get("/api/v1/audit", params={"before": "9223372036854775807"}, headers=token_for("root", "gc-admins")).status_code == 200


def test_filters_still_accept_ordinary_text(client: TestClient, token_for: Callable[..., dict[str, str]]) -> None:
    admin = token_for("root", "gc-admins")
    response = client.get("/api/v1/audit", params={"actor": "user@example.org|ü 日本", "action": "x.y", "result": ""}, headers=admin)
    assert (response.status_code, response.json()["items"]) == (200, [])


def run_record(database: str, entry: AuditEntry, result: str = "denied") -> None:
    async def scenario() -> None:
        db = Database(database)
        await db.open()
        try:
            await record(db, entry, result)
        finally:
            await db.close()

    asyncio.run(scenario())


def stored(database: str) -> list[tuple[Any, ...]]:
    return rows(database, "SELECT actor, role, set_id, result, details FROM audit_log ORDER BY id")


def test_a_refusal_whose_details_cannot_be_stored_keeps_a_minimal_row(database: str) -> None:
    entry = AuditEntry("eve", None, "role_assignment.put", None, str(uuid4()), {"subject": "x\x00", "role": "admin", "problem_code": "forbidden"})
    run_record(database, entry)
    assert stored(database) == [("eve", None, None, "denied", {"problem_code": "forbidden"})]


def test_an_actor_that_cannot_be_stored_is_replaced_in_the_retry(database: str) -> None:
    entry = AuditEntry("ev\x00e", "viewer", "deployment_set.create", None, str(uuid4()), {"name": "n", "problem_code": "forbidden"})
    run_record(database, entry)
    assert stored(database) == [("ev�e", "viewer", None, "denied", {"problem_code": "forbidden"})]


def test_a_set_id_that_no_longer_exists_does_not_lose_the_row(database: str) -> None:
    entry = AuditEntry("root", "admin", "deployment_set.create", uuid4(), str(uuid4()), {"name": "n", "problem_code": "internal"})
    run_record(database, entry, "error")
    assert stored(database) == [("root", "admin", None, "error", {"problem_code": "internal"})]


def test_a_failure_that_is_not_about_the_row_is_not_retried(database: str, capsys: pytest.CaptureFixture[str]) -> None:
    calls = 0
    real = audit_store.insert

    async def broken(conn: Any, **row: Any) -> None:
        nonlocal calls
        calls += 1
        raise psycopg.OperationalError("down")

    audit_store.insert = broken  # type: ignore[assignment]
    try:
        run_record(database, AuditEntry("eve", None, "a", None, str(uuid4()), {"problem_code": "forbidden"}))
    finally:
        audit_store.insert = real  # type: ignore[assignment]
    assert calls == 1 and stored(database) == []
    assert '"event":"audit_write_failed"' in capsys.readouterr().err


# --- no body, token, secret or DSN anywhere it must not be ---------------------------------------


def test_no_body_token_or_dsn_reaches_audit_outbox_problems_or_logs(
    make_client: Callable[..., TestClient], make_settings: Callable[..., Any], database: str,
    token_for: Callable[..., dict[str, str]], capsys: pytest.CaptureFixture[str],
) -> None:
    canary = "zcanary" + uuid4().hex  # a valid metadata.name, so the document still publishes
    dsn_marker = "dsncanary" + uuid4().hex
    settings = make_settings(dsn=make_conninfo(database, application_name=dsn_marker))
    client = make_client(settings=settings)
    admin, editor, publisher = token_for("root", "gc-admins"), token_for("ed", "gc-editors"), token_for("pub", "gc-publishers")
    set_id = create_set(client, admin)
    document = example_document()
    document["metadata"]["name"] = canary
    broken = copy.deepcopy(document)
    broken["spec"]["routes"][0]["matches"][0]["path"]["value"] = f"/{canary}?x"
    url = f"/api/v1/deployment-sets/{set_id}/draft"
    responses = [
        put_draft(client, editor, set_id, broken, 0),
        validate(client, editor, set_id),  # invalid
        publish(client, publisher, set_id, 0, 1),  # 409 not_validated
        put_draft(client, editor, set_id, document, 1),
        validate(client, editor, set_id),
        publish(client, publisher, set_id, 0, 2),
        client.put(url, json={"document": canary}, headers={**editor, "If-Match": '"2"'}),  # 422
        put_draft(client, editor, set_id, document, 0),  # 412
    ]
    assert [r.status_code for r in responses] == [200, 200, 409, 200, 200, 201, 422, 412]
    assert responses[1].json()["valid"] is False
    assert canary in rows(database, "SELECT convert_from(document, 'UTF8') FROM revisions")[0][0]  # it did flow through
    problems = [r.text for r in responses if r.headers["content-type"] == "application/problem+json"]
    assert len(problems) == 3 and all(canary not in text for text in problems)
    assert canary not in json.dumps(rows(database, "SELECT * FROM audit_log"), default=str)
    assert canary not in json.dumps(rows(database, "SELECT * FROM outbox"), default=str)
    log = capsys.readouterr().err
    assert '"event":"request"' in log
    assert canary not in log
    for headers in (admin, editor, publisher):
        token = headers["Authorization"].removeprefix("Bearer ")
        assert token not in log and token.rsplit(".", 1)[1] not in log
    assert dsn_marker not in log and settings.dsn not in log
