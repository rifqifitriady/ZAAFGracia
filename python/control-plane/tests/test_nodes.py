"""Node registry, fence and the nodes view (C2 spec §9)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any

import httpx2
import psycopg
import pytest
from conftest import create_set, example_document, execute, publish, put_draft, register_node, rows, run_app, validate
from fastapi import FastAPI
from fastapi.testclient import TestClient

Headers = Callable[..., dict[str, str]]


def audit(database: str, action: str) -> list[tuple[Any, ...]]:
    return rows(database, "SELECT actor, role, result, details FROM audit_log WHERE action = %s ORDER BY id", (action,))


def register(client: TestClient, headers: dict[str, str], node_id: str, set_id: str, **body: Any) -> httpx2.Response:
    return client.post("/api/v1/node-identities", json={"node_id": node_id, "set_id": set_id, **body}, headers=headers)


@pytest.fixture
def admin(token_for: Headers) -> dict[str, str]:
    return token_for("root", "gc-admins")


@pytest.fixture
def payments(client: TestClient, admin: dict[str, str]) -> str:
    return create_set(client, admin, "payments")


# --- node identities -----------------------------------------------------------------------------


def test_a_global_admin_registers_and_a_set_admin_reads_updates_and_deletes_a_node(
    client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers
) -> None:
    created = register(client, admin, "edge-1", payments, description="rack 4")
    assert created.status_code == 201, created.text
    assert created.headers["Location"] == "/api/v1/node-identities/edge-1"
    body = created.json()
    assert {k: body[k] for k in ("node_id", "set_id", "description", "created_by")} == {
        "node_id": "edge-1", "set_id": payments, "description": "rack 4", "created_by": "root",
    }
    pam = token_for("pam", "pay-admins")
    assert client.get("/api/v1/node-identities/edge-1", headers=pam).json() == body
    updated = client.put("/api/v1/node-identities/edge-1", json={"set_id": payments, "description": None}, headers=pam)
    assert (updated.status_code, updated.json()["description"], updated.json()["updated_by"]) == (200, None, "pam")
    assert client.delete("/api/v1/node-identities/edge-1", headers=pam).status_code == 204
    missing = client.get("/api/v1/node-identities/edge-1", headers=pam)
    assert (missing.status_code, missing.json()["code"]) == (404, "node_identity_not_found")
    assert audit(database, "node_identity.create") == [("root", "admin", "ok", {"node_id": "edge-1", "canary": False})]
    for action in ("node_identity.update", "node_identity.delete"):
        assert audit(database, action) == [("pam", "admin", "ok", {"node_id": "edge-1"})]


def test_a_set_admin_cannot_register_a_node_even_in_its_own_set(
    client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers
) -> None:
    """Owner decision OD1: node ids are one global namespace, so a set admin who
    could register any id could claim another team's node and receive its traffic."""
    pam = token_for("pam", "pay-admins")
    orders = create_set(client, admin, "orders")
    for target in (payments, orders):
        refused = register(client, pam, "edge-7", target)
        assert (refused.status_code, refused.json()["code"], refused.json()["required_role"]) == (403, "forbidden", "admin")
    assert audit(database, "node_identity.create") == [
        ("pam", None, "denied", {"node_id": "edge-7", "canary": False, "problem_code": "forbidden"}),
    ] * 2
    assert rows(database, "SELECT count(*) FROM node_identities") == [(0,)]
    # A global admin's role on a set comes from the global claim, so the same call goes through.
    assert register(client, admin, "edge-7", payments).status_code == 201


def test_only_admins_of_the_set_manage_its_nodes(client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers) -> None:
    orders = create_set(client, admin, "orders")
    for headers in (token_for("pub", "gc-publishers"), token_for("pv", "pay-viewers"), token_for("pam", "pay-admins")):
        response = register(client, headers, "edge-1", orders)
        assert (response.status_code, response.json()["required_role"]) == (403, "admin")
    assert [r[2] for r in audit(database, "node_identity.create")] == ["denied"] * 3
    assert register(client, admin, "edge-1", orders).status_code == 201
    pam = token_for("pam", "pay-admins")
    assert client.get("/api/v1/node-identities/edge-1", headers=pam).status_code == 403
    assert client.delete("/api/v1/node-identities/edge-1", headers=pam).status_code == 403
    assert audit(database, "node_identity.delete")[-1][2] == "denied"


def test_duplicates_unknown_sets_invalid_ids_and_set_changes_are_refused(
    client: TestClient, database: str, payments: str, admin: dict[str, str]
) -> None:
    assert register(client, admin, "edge-1", payments).status_code == 201
    duplicate = register(client, admin, "edge-1", payments)
    assert (duplicate.status_code, duplicate.json()["code"]) == (409, "node_identity_exists")
    unknown = register(client, admin, "edge-2", "00000000-0000-4000-8000-000000000000")
    assert (unknown.status_code, unknown.json()["code"]) == (404, "deployment_set_not_found")
    for bad in ("Edge", "-edge", "e" * 64, "edge_1"):
        invalid = register(client, admin, bad, payments)
        assert (invalid.status_code, invalid.json()["code"], invalid.json()["errors"][0]["pointer"]) == (422, "request_invalid", "/node_id")
    assert client.get("/api/v1/node-identities/Edge", headers=admin).status_code == 422
    long = register(client, admin, "edge-3", payments, description="x" * 257)
    assert (long.status_code, long.json()["errors"][0]["pointer"]) == (422, "/description")
    orders = create_set(client, admin, "orders")
    moved = client.put("/api/v1/node-identities/edge-1", json={"set_id": orders, "description": "x"}, headers=admin)
    assert (moved.status_code, moved.json()["code"]) == (409, "node_identity_set_immutable")
    assert audit(database, "node_identity.update")[-1][2:] == ("conflict", {"node_id": "edge-1", "problem_code": "node_identity_set_immutable"})
    assert rows(database, "SELECT set_id::text FROM node_identities") == [(payments,)]


def test_the_description_never_reaches_the_audit_log(client: TestClient, database: str, payments: str, admin: dict[str, str]) -> None:
    register(client, admin, "edge-1", payments, description="secret-description-marker")
    assert "secret-description-marker" not in str(rows(database, "SELECT details FROM audit_log"))


def test_listing_pages_by_node_id_and_shows_only_admin_sets(client: TestClient, payments: str, admin: dict[str, str], token_for: Headers) -> None:
    orders = create_set(client, admin, "orders")
    for node_id in ("edge-3", "edge-1", "edge-2"):
        register(client, admin, node_id, payments)
    register(client, admin, "other-1", orders)
    first = client.get("/api/v1/node-identities", params={"limit": 2}, headers=admin).json()
    assert [i["node_id"] for i in first["items"]] == ["edge-1", "edge-2"]
    second = client.get("/api/v1/node-identities", params={"limit": 2, "after": first["next_after"]}, headers=admin).json()
    assert ([i["node_id"] for i in second["items"]], second["next_after"]) == (["edge-3", "other-1"], "other-1")
    pam = token_for("pam", "pay-admins")
    assert [i["node_id"] for i in client.get("/api/v1/node-identities", headers=pam).json()["items"]] == ["edge-1", "edge-2", "edge-3"]
    assert client.get("/api/v1/node-identities", params={"set_id": orders}, headers=pam).status_code == 403
    assert client.get("/api/v1/node-identities", headers=token_for("v", "gc-viewers")).status_code == 403
    assert client.get("/api/v1/node-identities", params={"limit": 501}, headers=admin).status_code == 422


# --- fence ---------------------------------------------------------------------------------------


def test_fence_raises_the_epoch_past_every_reported_one(client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers) -> None:
    fence = lambda headers: client.post(f"/api/v1/deployment-sets/{payments}/fence", headers=headers)  # noqa: E731
    denied = fence(token_for("pub", "gc-publishers"))
    assert (denied.status_code, denied.json()["required_role"]) == (403, "admin")
    first = fence(admin)
    assert (first.status_code, first.json()) == (200, {"set_id": payments, "epoch": 2, "previous_epoch": 1})
    register_node(database, "edge-1", payments)
    execute(database, "INSERT INTO node_status (node_id, reported_epoch) VALUES ('edge-1', 7)")
    assert fence(admin).json() == {"set_id": payments, "epoch": 8, "previous_epoch": 2}
    assert [(r[2], r[3]) for r in audit(database, "deployment_set.fence")] == [
        ("denied", {"problem_code": "forbidden"}),
        ("ok", {"epoch": 2, "previous_epoch": 1}),
        ("ok", {"epoch": 8, "previous_epoch": 2, "reported_epochs": [{"node_id": "edge-1", "reported_epoch": 7}]}),
    ]


BIGINT_MAX = 2**63 - 1


def test_a_node_reported_epoch_cannot_exhaust_the_set_epoch(database: str, payments: str) -> None:
    """At the database level: a compromised node reports epoch 2^63-2 in Hello.
    Before the bound, the first fence set the epoch to 2^63-1 and every later one failed with
    `bigint out of range`; the only-increase trigger then blocked any repair."""
    from uuid import UUID

    from gateway_control.store import epochs
    from gateway_control.store.pool import Database

    register_node(database, "edge-1", payments)
    execute(database, "INSERT INTO node_status (node_id, reported_epoch) VALUES ('edge-1', %s)", (BIGINT_MAX - 1,))

    async def fence_twice() -> list[str]:
        db = Database(database)
        await db.open()
        outcomes: list[str] = []
        try:
            for _ in range(2):
                try:
                    async with db.connection() as conn, conn.transaction():
                        await epochs.fence(conn, UUID(payments), "test")
                    outcomes.append("ok")
                except Exception as error:  # noqa: BLE001 - the outcome is what the test compares
                    outcomes.append(type(error).__name__)
        finally:
            await db.close()
        return outcomes

    epoch = lambda: rows(database, "SELECT epoch FROM set_epochs WHERE set_id = %s", (payments,))  # noqa: E731
    # Before the bound: ["ok", "NumericValueOutOfRange"] and the epoch stuck at 2^63-1.
    assert asyncio.run(fence_twice()) == ["ReportedEpochOutOfRange"] * 2
    assert epoch() == [(1,)]
    # The way out the 409 names: drop the node's registration (and with it what it reported).
    execute(database, "DELETE FROM node_identities WHERE node_id = 'edge-1'")
    assert asyncio.run(fence_twice()) == ["ok", "ok"]
    assert epoch() == [(3,)]


def test_fence_refuses_a_reported_epoch_beyond_the_bound_and_names_the_nodes(
    client: TestClient, database: str, payments: str, admin: dict[str, str]
) -> None:
    from gateway_control.store.epochs import MAX_EPOCH_JUMP

    fence = lambda: client.post(f"/api/v1/deployment-sets/{payments}/fence", headers=admin)  # noqa: E731
    for node_id, reported in (("edge-1", 1 + MAX_EPOCH_JUMP), ("edge-2", 2 + MAX_EPOCH_JUMP), ("edge-3", BIGINT_MAX)):
        register(client, admin, node_id, payments)
        execute(database, "INSERT INTO node_status (node_id, reported_epoch) VALUES (%s, %s)", (node_id, reported))
    refused = fence()
    assert (refused.status_code, refused.json()["code"], refused.json()["node_ids"]) == (409, "reported_epoch_out_of_range", ["edge-3", "edge-2"])
    assert rows(database, "SELECT epoch FROM set_epochs WHERE set_id = %s", (payments,)) == [(1,)]
    assert audit(database, "deployment_set.fence")[-1][2:] == (
        "conflict",
        {
            "problem_code": "reported_epoch_out_of_range",
            "reported_epochs": [{"node_id": "edge-3", "reported_epoch": BIGINT_MAX}, {"node_id": "edge-2", "reported_epoch": 1002}],
        },
    )
    for node_id in ("edge-2", "edge-3"):
        assert client.delete(f"/api/v1/node-identities/{node_id}", headers=admin).status_code == 204
    # Exactly the bound is still allowed.
    assert fence().json() == {"set_id": payments, "epoch": 2 + MAX_EPOCH_JUMP, "previous_epoch": 1}
    assert audit(database, "deployment_set.fence")[-1][3]["reported_epochs"] == [{"node_id": "edge-1", "reported_epoch": 1 + MAX_EPOCH_JUMP}]


def test_fence_gives_epoch_exhausted_instead_of_overflowing(client: TestClient, database: str, payments: str, admin: dict[str, str]) -> None:
    execute(database, "UPDATE set_epochs SET epoch = %s WHERE set_id = %s", (BIGINT_MAX, payments))
    exhausted = client.post(f"/api/v1/deployment-sets/{payments}/fence", headers=admin)
    assert (exhausted.status_code, exhausted.json()["code"]) == (409, "epoch_exhausted")
    assert audit(database, "deployment_set.fence")[-1][2:] == ("conflict", {"problem_code": "epoch_exhausted"})
    assert rows(database, "SELECT epoch FROM set_epochs WHERE set_id = %s", (payments,)) == [(BIGINT_MAX,)]


def test_fence_waits_for_the_set_lock_and_gives_set_busy(client: TestClient, database: str, payments: str, admin: dict[str, str]) -> None:
    locked, release = threading.Event(), threading.Event()

    def hold() -> None:
        with psycopg.connect(database, autocommit=True) as conn, conn.transaction():
            conn.execute("SELECT id FROM deployment_sets WHERE id = %s FOR UPDATE", (payments,))
            locked.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    locked.wait(10)
    try:
        busy = client.post(f"/api/v1/deployment-sets/{payments}/fence", headers=admin)
    finally:
        release.set()
        holder.join()
    assert (busy.status_code, busy.json()["code"], busy.headers["Retry-After"]) == (503, "set_busy", "1")
    assert rows(database, "SELECT epoch FROM set_epochs WHERE set_id = %s", (payments,)) == [(1,)]


def test_fence_and_publish_serialise_on_the_set(
    make_app: Callable[..., FastAPI], client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers
) -> None:
    publisher = token_for("pub", "gc-publishers", "gc-editors")
    assert put_draft(client, publisher, payments, example_document(), 0).status_code == 200
    assert validate(client, publisher, payments).status_code == 200

    async def both(http: httpx2.AsyncClient) -> list[int]:
        responses = await asyncio.gather(
            http.post(f"/api/v1/deployment-sets/{payments}/publish", json={"draft_version": 1}, headers={**publisher, "If-Match": '"0"'}),
            http.post(f"/api/v1/deployment-sets/{payments}/fence", headers=admin),
        )
        return [r.status_code for r in responses]

    assert asyncio.run(run_app(make_app(), both)) == [201, 200]
    assert rows(database, "SELECT epoch FROM set_epochs WHERE set_id = %s", (payments,)) == [(2,)]
    assert publish(client, publisher, payments, 1, 1).status_code == 409  # no_changes: the revision exists


# --- the nodes view ------------------------------------------------------------------------------


def test_nodes_before_any_publish_and_for_a_node_that_never_connected(client: TestClient, database: str, payments: str, token_for: Headers) -> None:
    register_node(database, "edge-1", payments, "rack 4")
    body = client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=token_for("v", "pay-viewers")).json()
    assert body["desired"] == {"set_id": payments, "epoch": 1, "generation": 0, "content_sha256": None}
    assert body["rollout"] is None
    assert body["summary"] == {"registered": 1, "connected": 0, "converged": 0, "nacked": 0, "cohort": 0,
                               "generations": [{"epoch": None, "generation": None, "nodes": 1}]}
    [item] = body["items"]
    assert {k: item[k] for k in ("node_id", "description", "connected", "active", "converged", "last_result", "compatibility",
                                  "canary", "cohort", "desired", "stale_after")} == {
        "node_id": "edge-1", "description": "rack 4", "connected": False, "active": None, "converged": False,
        "last_result": None, "compatibility": "unknown", "canary": False, "cohort": False, "desired": None, "stale_after": None,
    }
    assert client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=token_for("n")).status_code == 403


def test_nodes_show_convergence_results_and_the_90_second_connected_rule(
    client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers
) -> None:
    editor = token_for("ed", "gc-publishers", "gc-editors")
    put_draft(client, editor, payments, example_document(), 0)
    validate(client, editor, payments)
    revision = publish(client, editor, payments, 0, 1).json()
    sha = bytes.fromhex(revision["content_sha256"])
    for node_id in ("edge-1", "edge-2", "edge-3"):
        register_node(database, node_id, payments)
    execute(
        database,
        """INSERT INTO node_status (node_id, connected, last_seen_at, active_epoch, active_generation, active_sha256,
                                    last_result, last_result_epoch, last_result_generation, last_result_at, cert_serial)
           VALUES ('edge-1', true, now(), 1, 1, %s, 'ack', 1, 1, now(), 'ab12'),
                  ('edge-2', true, now() - interval '100 seconds', NULL, NULL, NULL, 'nack', 1, 1, now(), NULL)""",
        (sha,),
    )
    execute(database, """UPDATE node_status SET last_errors = '[{"code": "RESTART_REQUIRED", "pointer": "/spec/listeners/0/address", "message": "m"}]' WHERE node_id = 'edge-2'""")
    body = client.get(f"/api/v1/deployment-sets/{payments}/nodes", params={"limit": 2}, headers=admin).json()
    assert body["summary"] == {"registered": 3, "connected": 1, "converged": 1, "nacked": 1, "cohort": 0, "generations": [
        {"epoch": 1, "generation": 1, "nodes": 1}, {"epoch": None, "generation": None, "nodes": 2},
    ]}
    one, two = body["items"]
    assert (one["connected"], one["converged"], one["active"], one["certificate"]["serial"]) == (
        True, True, {"epoch": 1, "generation": 1, "content_sha256": sha.hex()}, "ab12",
    )
    assert (two["connected"], two["converged"], two["last_result"]["status"]) == (False, False, "nack")
    assert two["last_result"]["errors"][0]["code"] == "RESTART_REQUIRED"
    assert body["next_after"] == "edge-2"
    rest = client.get(f"/api/v1/deployment-sets/{payments}/nodes", params={"after": "edge-2"}, headers=admin).json()
    assert ([i["node_id"] for i in rest["items"]], rest["next_after"]) == (["edge-3"], None)


# --- more edges (beyond the brief) ---------------------------------------------------------------


def test_control_characters_are_refused_with_422(client: TestClient, payments: str, admin: dict[str, str]) -> None:
    for description in ("a\nb", "a\x00b", "a\x7fb", "a\x1fb"):
        response = register(client, admin, "edge-1", payments, description=description)
        assert (response.status_code, response.json()["errors"][0]["pointer"]) == (422, "/description"), repr(description)
    trailing = register(client, admin, "edge-1\n", payments)
    assert (trailing.status_code, trailing.json()["errors"][0]["pointer"]) == (422, "/node_id")
    # An invalid node id in a path is 422 with pointer "" (constraints decision 10); an encoded
    # slash makes another path, which no route matches.
    for path in ("edge-1%0A", "edge%00", "Edge", "-edge", "a" * 64):
        response = client.get(f"/api/v1/node-identities/{path}", headers=admin)
        assert (response.status_code, [e["pointer"] for e in response.json()["errors"]]) == (422, [""]), path
    assert client.get("/api/v1/node-identities/a%2Fb", headers=admin).status_code == 404
    assert client.get("/api/v1/node-identities", params={"after": "Bad\n"}, headers=admin).status_code == 422
    assert client.put("/api/v1/node-identities/edge-1", json={"set_id": payments, "description": "a\x00"}, headers=admin).status_code == 422
    assert rows_count(client, admin) == 0


def rows_count(client: TestClient, headers: dict[str, str]) -> int:
    return len(client.get("/api/v1/node-identities", headers=headers).json()["items"])


def test_unknown_nodes_and_bodies(client: TestClient, database: str, payments: str, admin: dict[str, str]) -> None:
    put = lambda body: client.put("/api/v1/node-identities/ghost", json=body, headers=admin)  # noqa: E731
    assert (put({"set_id": payments, "description": None}).json()["code"]) == "node_identity_not_found"
    assert client.delete("/api/v1/node-identities/ghost", headers=admin).json()["code"] == "node_identity_not_found"
    assert register(client, admin, "edge-1", payments).status_code == 201
    for body in ({"set_id": payments}, {"set_id": payments, "description": None, "extra": 1}, {"description": None}):
        assert client.put("/api/v1/node-identities/edge-1", json=body, headers=admin).status_code == 422
    assert client.post("/api/v1/node-identities", json={"node_id": "edge-2", "set_id": payments, "x": 1}, headers=admin).status_code == 422
    assert client.post("/api/v1/node-identities", content=b"{}", headers=admin).status_code == 415
    assert client.get("/api/v1/node-identities/edge-1").status_code == 401
    # nothing but the denied and ok rows exists for writes that failed validation
    assert [r[2] for r in audit(database, "node_identity.create")] == ["ok"]


def test_a_stale_role_check_cannot_touch_a_node_that_moved_to_another_set(database: str, payments: str, client: TestClient, admin: dict[str, str]) -> None:
    from uuid import UUID

    from gateway_control.store import node_identities as store
    from gateway_control.store.pool import Database

    orders = create_set(client, admin, "orders")
    register_node(database, "edge-1", orders)

    async def scenario() -> tuple[object, bool, bool]:
        db = Database(database)
        await db.open()
        try:
            async with db.connection() as conn, conn.transaction():
                stale = await store.update(conn, "edge-1", "x", "pam", set_id=UUID(payments))
                refused = await store.delete(conn, "edge-1", set_id=UUID(payments))
                allowed = await store.delete(conn, "edge-1", set_id=UUID(orders))
            return stale, refused, allowed
        finally:
            await db.close()

    assert asyncio.run(scenario()) == (None, False, True)


def test_deleting_a_node_drops_its_status_and_a_viewer_cannot_fence(client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers) -> None:
    register(client, admin, "edge-1", payments)
    execute(database, "INSERT INTO node_status (node_id, connected, last_seen_at) VALUES ('edge-1', true, now())")
    assert client.delete("/api/v1/node-identities/edge-1", headers=admin).status_code == 204
    assert rows(database, "SELECT count(*) FROM node_status") == [(0,)]
    assert client.post(f"/api/v1/deployment-sets/{payments}/fence", headers=token_for("v", "pay-viewers")).status_code == 403
    unknown = client.post("/api/v1/deployment-sets/00000000-0000-4000-8000-000000000000/fence", headers=admin)
    assert (unknown.status_code, unknown.json()["code"]) == (404, "deployment_set_not_found")
    assert rows(database, "SELECT epoch FROM set_epochs WHERE set_id = %s", (payments,)) == [(1,)]


def test_fence_never_lowers_the_epoch_below_the_current_one(client: TestClient, database: str, payments: str, admin: dict[str, str]) -> None:
    register_node(database, "edge-1", payments)
    execute(database, "INSERT INTO node_status (node_id, reported_epoch) VALUES ('edge-1', 0)")
    fence = lambda: client.post(f"/api/v1/deployment-sets/{payments}/fence", headers=admin).json()["epoch"]  # noqa: E731
    assert [fence(), fence(), fence()] == [2, 3, 4]


def test_nodes_paging_limits_and_unknown_sets(client: TestClient, database: str, payments: str, admin: dict[str, str]) -> None:
    assert client.get(f"/api/v1/deployment-sets/{payments}/nodes", params={"limit": 501}, headers=admin).status_code == 422
    assert client.get(f"/api/v1/deployment-sets/{payments}/nodes", params={"limit": 0}, headers=admin).status_code == 422
    assert client.get(f"/api/v1/deployment-sets/{payments}/nodes", params={"after": "Bad"}, headers=admin).status_code == 422
    assert client.get("/api/v1/deployment-sets/00000000-0000-4000-8000-000000000000/nodes", headers=admin).status_code == 404
    other = create_set(client, admin, "orders")
    register_node(database, "edge-1", other)
    assert client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=admin).json()["items"] == []


# --- C3: canary flag and the rollout view (spec §7.1, §11) ---------------------------------------


def test_the_canary_flag_on_a_registration(client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers) -> None:
    created = register(client, admin, "edge-1", payments, canary=True)
    assert (created.status_code, created.json()["canary"]) == (201, True)
    assert register(client, admin, "edge-2", payments).json()["canary"] is False
    pam = token_for("pam", "pay-admins")
    kept = client.put("/api/v1/node-identities/edge-1", json={"set_id": payments, "description": "rack 4"}, headers=pam)
    assert (kept.status_code, kept.json()["canary"]) == (200, True)
    cleared = client.put("/api/v1/node-identities/edge-1", json={"set_id": payments, "description": None, "canary": False}, headers=pam)
    assert (cleared.status_code, cleared.json()["canary"]) == (200, False)
    for bad in (None, "true", 1):
        refused = client.put("/api/v1/node-identities/edge-1", json={"set_id": payments, "description": None, "canary": bad}, headers=pam)
        assert (refused.status_code, [e["pointer"] for e in refused.json()["errors"]]) == (422, ["/canary"])
    assert register(client, admin, "edge-3", payments, canary="yes").status_code == 422
    listed = client.get("/api/v1/node-identities", params={"set_id": payments}, headers=pam).json()["items"]
    assert [(i["node_id"], i["canary"]) for i in listed] == [("edge-1", False), ("edge-2", False)]
    assert client.get("/api/v1/node-identities/edge-1", headers=pam).json()["canary"] is False
    assert audit(database, "node_identity.create") == [
        ("root", "admin", "ok", {"node_id": "edge-1", "canary": True}),
        ("root", "admin", "ok", {"node_id": "edge-2", "canary": False}),
    ]
    assert audit(database, "node_identity.update") == [
        ("pam", "admin", "ok", {"node_id": "edge-1"}),
        ("pam", "admin", "ok", {"node_id": "edge-1", "canary": False}),
    ]


def publish_variant(client: TestClient, headers: dict[str, str], set_id: str, n: int) -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = f"variant-{n}"
    draft = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=headers).json()["version"]
    version = put_draft(client, headers, set_id, document, draft).json()["version"]
    assert validate(client, headers, set_id).json()["valid"] is True
    response = publish(client, headers, set_id, n - 1, version)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def status_row(database: str, node_id: str, *, connected: bool, active: tuple[int, int, bytes] | None,
               last_seen: str = "now()", disconnected: str = "NULL") -> None:
    epoch, generation, sha = active if active else (None, None, None)
    execute(
        database,
        f"""INSERT INTO node_status (node_id, connected, last_seen_at, disconnected_at, active_epoch, active_generation, active_sha256)
            VALUES (%s, %s, {last_seen}, {disconnected}, %s, %s, %s)""",
        (node_id, connected, epoch, generation, sha),
    )


def test_nodes_during_a_canary_and_after_promotion(client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers) -> None:
    publisher = token_for("pub", "gc-publishers", "gc-editors")
    for node_id in ("edge-a", "edge-b", "edge-c"):
        register_node(database, node_id, payments)
    one = publish_variant(client, publisher, payments, 1)
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-a'")
    two = publish_variant(client, publisher, payments, 2)
    sha1, sha2 = bytes.fromhex(one["content_sha256"]), bytes.fromhex(two["content_sha256"])
    status_row(database, "edge-a", connected=True, active=(1, 2, sha2))
    status_row(database, "edge-b", connected=True, active=(1, 1, sha1))
    url = f"/api/v1/deployment-sets/{payments}/nodes"
    body = client.get(url, headers=token_for("v", "pay-viewers")).json()
    assert body["desired"]["generation"] == 2
    assert body["rollout"] == {"id": two["rollout"]["id"], "state": "canary", "mode": "canary", "target_generation": 2, "baseline_generation": 1}
    assert body["summary"] == {"registered": 3, "connected": 2, "converged": 2, "nacked": 0, "cohort": 1, "generations": [
        {"epoch": 1, "generation": 2, "nodes": 1}, {"epoch": 1, "generation": 1, "nodes": 1}, {"epoch": None, "generation": None, "nodes": 1},
    ]}
    view = {i["node_id"]: (i["canary"], i["cohort"], i["desired"], i["converged"]) for i in body["items"]}
    ref1 = {"epoch": 1, "generation": 1, "content_sha256": sha1.hex()}
    ref2 = {"epoch": 1, "generation": 2, "content_sha256": sha2.hex()}
    assert view == {"edge-a": (True, True, ref2, True), "edge-b": (False, False, ref1, True), "edge-c": (False, False, ref1, False)}

    promoted = client.post(f"/api/v1/deployment-sets/{payments}/rollouts/{two['rollout']['id']}/promote", headers={**admin, "If-Match": '"1"'})
    assert promoted.status_code == 200, promoted.text
    body = client.get(url, headers=admin).json()
    assert (body["rollout"]["state"], body["summary"]["converged"], body["summary"]["cohort"]) == ("promoted", 1, 0)
    view = {i["node_id"]: (i["cohort"], i["desired"], i["converged"]) for i in body["items"]}
    assert view == {"edge-a": (False, ref2, True), "edge-b": (False, ref2, False), "edge-c": (False, ref2, False)}


def test_a_first_publish_with_canaries_leaves_the_other_nodes_without_a_desired_revision(
    client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers
) -> None:
    register_node(database, "edge-a", payments)
    register_node(database, "edge-b", payments)
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-a'")
    publish_variant(client, token_for("pub", "gc-publishers", "gc-editors"), payments, 1)
    body = client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=admin).json()
    assert body["rollout"]["baseline_generation"] is None
    assert [(i["node_id"], i["desired"] is not None) for i in body["items"]] == [("edge-a", True), ("edge-b", False)]


def test_stale_after_estimates_when_a_disconnected_node_runs_out(
    client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers
) -> None:
    policy = client.put(f"/api/v1/deployment-sets/{payments}/policy", json={"canary_soak_seconds": 300, "max_stale_seconds": 1800},
                        headers={**admin, "If-Match": '"0"'})
    assert policy.status_code == 200, policy.text
    for node_id in ("edge-1", "edge-2", "edge-3"):
        register_node(database, node_id, payments)
    sha = bytes.fromhex(publish_variant(client, token_for("pub", "gc-publishers", "gc-editors"), payments, 1)["content_sha256"])
    status_row(database, "edge-1", connected=False, active=(1, 1, sha),
               last_seen="'2026-01-01T10:00:00Z'", disconnected="'2026-01-01T10:01:00Z'")
    status_row(database, "edge-2", connected=True, active=(1, 1, sha))
    status_row(database, "edge-3", connected=False, active=None, last_seen="'2026-01-01T10:00:00Z'")
    items = client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=admin).json()["items"]
    assert [(i["node_id"], i["stale_after"]) for i in items] == [("edge-1", "2026-01-01T10:31:00Z"), ("edge-2", None), ("edge-3", None)]
    # A connected flag whose heartbeat is older than 90 s counts as disconnected.
    execute(database, "UPDATE node_status SET last_seen_at = '2026-01-01T11:00:00Z', disconnected_at = NULL WHERE node_id = 'edge-2'")
    items = client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=admin).json()["items"]
    assert items[1]["stale_after"] == "2026-01-01T11:30:00Z"


def test_nodes_list_what_each_node_answered_for_each_key_set(client: TestClient, database: str, payments: str, admin: dict[str, str]) -> None:
    for node_id in ("edge-1", "edge-2"):
        register_node(database, node_id, payments)
    for key_set, generation in (("partners", 5), ("legacy", 2)):
        execute(database, "INSERT INTO key_sets (set_id, id, kind, generation, created_by) VALUES (%s, %s, 'api_key', %s, 'test')", (payments, key_set, generation))
    for node_id, key_set, generation, result, code in (
        ("edge-1", "partners", 3, "ack", None), ("edge-1", "legacy", 1, "nack", "CREDENTIAL_SET_INVALID"), ("edge-2", "partners", 5, "ack", None),
    ):
        execute(
            database,
            "INSERT INTO node_credential_status (set_id, node_id, key_set, epoch, generation, result, error_code) VALUES (%s, %s, %s, 1, %s, %s, %s)",
            (payments, node_id, key_set, generation, result, code),
        )
    items = client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=admin).json()["items"]
    shown = {i["node_id"]: [{k: c[k] for k in ("key_set", "epoch", "generation", "result", "error_code", "lag")} for c in i["credentials"]] for i in items}
    assert shown == {
        "edge-1": [
            {"key_set": "legacy", "epoch": 1, "generation": 1, "result": "nack", "error_code": "CREDENTIAL_SET_INVALID", "lag": 1},
            {"key_set": "partners", "epoch": 1, "generation": 3, "result": "ack", "error_code": None, "lag": 2},
        ],
        "edge-2": [{"key_set": "partners", "epoch": 1, "generation": 5, "result": "ack", "error_code": None, "lag": 0}],
    }
    assert all(c["updated_at"].endswith("Z") for i in items for c in i["credentials"])
    # A key set the node never answered for is simply absent, and a node with no answer has an empty list.
    execute(database, "DELETE FROM node_credential_status WHERE node_id = 'edge-2'")
    items = client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=admin).json()["items"]
    assert [i["credentials"] for i in items if i["node_id"] == "edge-2"] == [[]]
