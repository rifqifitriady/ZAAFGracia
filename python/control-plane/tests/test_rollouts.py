"""The rollouts API (C3 spec §7.1, §7.3): list and detail for viewers, forced promotion (admin) and
manual halt (publisher) with If-Match on the rollout version, audit and NOTIFY."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID

import psycopg
import pytest
from conftest import create_set, example_document, execute, publish, put_draft, register_node, rows, seed_secret, validate
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from test_rollback import race

from gateway_control.store import rollouts as rollouts_store
from gateway_control.store.drafts import canonical_bytes

Headers = Callable[..., dict[str, str]]


@pytest.fixture
def roles(token_for: Headers) -> dict[str, dict[str, str]]:
    return {
        "admin": token_for("root", "gc-admins"),
        "editor": token_for("ed", "gc-editors"),
        "publisher": token_for("pub", "gc-publishers"),
        "viewer": token_for("vic", "pay-viewers"),
    }


def variant(n: int) -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = f"variant-{n}"
    return document


def sha_of(n: int) -> bytes:
    return hashlib.sha256(canonical_bytes(variant(n))).digest()


def publish_variants(client: TestClient, roles: dict[str, dict[str, str]], set_id: str, numbers: range) -> list[dict[str, Any]]:
    """Publishes variant(n) for each n as the next generation; returns each response's `rollout`."""
    created = []
    for n in numbers:
        draft = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=roles["editor"]).json()["version"]
        version = put_draft(client, roles["editor"], set_id, variant(n), draft).json()["version"]
        assert validate(client, roles["editor"], set_id).json()["valid"] is True
        response = publish(client, roles["publisher"], set_id, n - 1, version)
        assert response.status_code == 201, response.text
        created.append(response.json()["rollout"])
    return created


@pytest.fixture
def payments(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> str:
    """The set `payments` with soak 300, canary node edge-a and default node edge-b; generation 1 promoted
    (no canary yet), generation 2 in canary."""
    set_id = create_set(client, roles["admin"], "payments")
    register_node(database, "edge-a", set_id)
    register_node(database, "edge-b", set_id)
    publish_variants(client, roles, set_id, range(1, 2))
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-a'")
    publish_variants(client, roles, set_id, range(2, 3))
    return set_id


def node_status(database: str, node_id: str, *, connected: bool, active: tuple[int, int, bytes] | None,
                result: tuple[str, int, int, list[dict[str, str]]] | None = None) -> None:
    epoch, generation, sha = active if active else (None, None, None)
    status, r_epoch, r_generation, errors = result if result else (None, None, None, [])
    execute(
        database,
        """INSERT INTO node_status (node_id, connected, connected_at, last_seen_at, active_epoch, active_generation, active_sha256,
                                    last_result, last_result_epoch, last_result_generation, last_result_at, last_errors)
           VALUES (%s, %s, now(), now(), %s, %s, %s, %s, %s, %s, CASE WHEN %s::text IS NULL THEN NULL ELSE now() END, %s)""",
        (node_id, connected, epoch, generation, sha, status, r_epoch, r_generation, status, json.dumps(errors)),
    )


def rollout_url(set_id: str, rollout_id: str, action: str = "") -> str:
    return f"/api/v1/deployment-sets/{set_id}/rollouts/{rollout_id}" + (f"/{action}" if action else "")


def open_rollout(database: str, set_id: str) -> str:
    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts WHERE set_id = %s AND state IN ('canary', 'blocked', 'halted')", (set_id,))
    return str(rollout_id)


def test_the_list_is_newest_first_with_paging(client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str) -> None:
    publish_variants(client, roles, payments, range(3, 4))
    url = f"/api/v1/deployment-sets/{payments}/rollouts"
    listed = client.get(url, headers=roles["viewer"]).json()
    assert [(i["target_generation"], i["state"], i["mode"], i["baseline_generation"], i["cohort_size"]) for i in listed["items"]] == [
        (3, "canary", "canary", 1, 1), (2, "superseded", "canary", 1, 1), (1, "promoted", "immediate", None, 0),
    ]
    assert listed["next_before"] is None
    first = listed["items"][2]
    assert set(first) == {"id", "state", "mode", "target_generation", "baseline_generation", "cohort_size", "created_by", "created_at",
                          "promoted_at", "ended_at"}
    assert (first["created_by"], first["promoted_at"] is not None, first["ended_at"] is not None) == ("pub", True, True)
    page = client.get(url, params={"limit": 2}, headers=roles["viewer"]).json()
    assert ([i["target_generation"] for i in page["items"]], page["next_before"]) == ([3, 2], 2)
    rest = client.get(url, params={"limit": 2, "before": 2}, headers=roles["viewer"]).json()
    assert ([i["target_generation"] for i in rest["items"]], rest["next_before"]) == ([1], None)
    exact = client.get(url, params={"limit": 3}, headers=roles["viewer"]).json()
    assert ([i["target_generation"] for i in exact["items"]], exact["next_before"]) == ([3, 2, 1], None)
    last = client.get(url, params={"limit": 1, "before": 2}, headers=roles["viewer"]).json()
    assert ([i["target_generation"] for i in last["items"]], last["next_before"]) == ([1], None)
    assert client.get(url, params={"limit": 201}, headers=roles["viewer"]).status_code == 422
    assert client.get(url, params={"before": 0}, headers=roles["viewer"]).status_code == 422
    assert client.get(url, headers=roles["editor"]).status_code == 200


def test_the_detail_shows_target_baseline_cohort_and_counts(client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str) -> None:
    rollout_id = open_rollout(database, payments)
    node_status(database, "edge-a", connected=True, active=(1, 2, sha_of(2)), result=("ack", 1, 2, []))
    node_status(database, "edge-b", connected=False, active=(1, 1, sha_of(1)))
    register_node(database, "edge-c", payments)
    response = client.get(rollout_url(payments, rollout_id), headers=roles["viewer"])
    assert (response.status_code, response.headers["ETag"]) == (200, '"1"')
    body = response.json()
    assert {k: body[k] for k in ("id", "set_id", "state", "mode", "version", "soak_seconds", "gate_since", "promote_after",
                                  "created_by", "promoted_by", "promoted_at", "halted_by", "ended_at", "halt_reason")} == {
        "id": rollout_id, "set_id": payments, "state": "canary", "mode": "canary", "version": 1, "soak_seconds": 300,
        "gate_since": None, "promote_after": None, "created_by": "pub", "promoted_by": None, "promoted_at": None,
        "halted_by": None, "ended_at": None, "halt_reason": [],
    }
    assert body["target"] == {"generation": 2, "content_sha256": sha_of(2).hex(), "kind": "publish", "rollback_of": None}
    assert body["baseline"] == {"generation": 1, "content_sha256": sha_of(1).hex()}
    [member] = body["cohort"]
    assert {k: member[k] for k in ("node_id", "registered", "connected", "active", "on_target")} == {
        "node_id": "edge-a", "registered": True, "connected": True,
        "active": {"epoch": 1, "generation": 2, "content_sha256": sha_of(2).hex()}, "on_target": True,
    }
    assert {k: member["last_result"][k] for k in ("status", "epoch", "generation", "errors")} == {"status": "ack", "epoch": 1, "generation": 2, "errors": []}
    assert body["counts"] == {"on_target": 1, "on_baseline": 1, "other": 0, "none": 1}

    execute(database, "UPDATE rollouts SET gate_since = '2026-12-15T10:00:00Z' WHERE id = %s", (rollout_id,))
    execute(database, "DELETE FROM node_identities WHERE node_id = 'edge-a'")
    body = client.get(rollout_url(payments, rollout_id), headers=roles["viewer"]).json()
    assert (body["gate_since"], body["promote_after"]) == ("2026-12-15T10:00:00Z", "2026-12-15T10:05:00Z")
    assert body["cohort"] == [{"node_id": "edge-a", "registered": False, "connected": False, "active": None, "on_target": False, "last_result": None}]
    assert body["counts"] == {"on_target": 0, "on_baseline": 1, "other": 0, "none": 1}


def test_an_unknown_rollout_or_one_of_another_set_is_not_found(client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str) -> None:
    other = create_set(client, roles["admin"], "other")
    rollout_id = open_rollout(database, payments)
    for set_id, rid in ((other, rollout_id), (payments, "00000000-0000-0000-0000-000000000000"), (payments, "not-a-uuid")):
        response = client.get(rollout_url(set_id, rid), headers=roles["admin"])
        assert (response.status_code, response.json()["code"]) == (404, "rollout_not_found")
        promoted = client.post(rollout_url(set_id, rid, "promote"), headers={**roles["admin"], "If-Match": '"1"'})
        assert (promoted.status_code, promoted.json()["code"]) == (404, "rollout_not_found")


def test_a_forced_promotion_by_an_admin(client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str, capsys: pytest.CaptureFixture[str]) -> None:
    rollout_id = open_rollout(database, payments)
    with psycopg.connect(database, autocommit=True) as listener:
        listener.execute("LISTEN gateway_control_outbox")
        publisher = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["publisher"], "If-Match": '"1"'})
        assert (publisher.status_code, publisher.json()["required_role"]) == (403, "admin")
        missing = client.post(rollout_url(payments, rollout_id, "promote"), headers=roles["admin"])
        assert (missing.status_code, missing.json()["code"]) == (428, "precondition_required")
        stale = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["admin"], "If-Match": '"0"'})
        assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "version_conflict", '"1"')
        response = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["admin"], "If-Match": '"1"'})
        assert response.status_code == 200, response.text
        payloads = [n.payload for n in listener.notifies(timeout=1.0, stop_after=1)]
    assert payloads == [payments]
    assert response.headers["ETag"] == '"2"'
    body = response.json()
    assert (body["state"], body["version"], body["promoted_by"], body["promoted_at"] is not None, body["ended_at"] is not None) == (
        "promoted", 2, "root", True, True,
    )
    again = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["admin"], "If-Match": '"2"'})
    assert (again.status_code, again.json()["code"]) == (409, "rollout_not_open")
    assert rows(database, "SELECT actor, role, result, details FROM audit_log WHERE action = 'rollout.promote' ORDER BY id") == [
        ("pub", "publisher", "denied", {"problem_code": "forbidden"}),
        ("root", "admin", "conflict", {"problem_code": "precondition_required"}),
        ("root", "admin", "conflict", {"rollout_id": rollout_id, "problem_code": "version_conflict"}),
        ("root", "admin", "ok", {"rollout_id": rollout_id, "generation": 2, "forced": True, "previous_state": "canary", "state": "promoted"}),
        ("root", "admin", "conflict", {"rollout_id": rollout_id, "problem_code": "rollout_not_open"}),
    ]
    [line] = [json.loads(x) for x in capsys.readouterr().err.splitlines() if '"rollout_state"' in x]
    assert {k: line[k] for k in ("set_id", "rollout_id", "from", "to", "reason")} == {
        "set_id": payments, "rollout_id": rollout_id, "from": "canary", "to": "promoted", "reason": "forced",
    }
    assert rows(database, "SELECT state, version, promoted_by, promoted_at IS NOT NULL, ended_at IS NOT NULL, halted_by FROM rollouts WHERE id = %s",
                (rollout_id,)) == [("promoted", 2, "root", True, True, None)]


@pytest.mark.parametrize("state", ["blocked", "halted"])
def test_promote_works_from_every_open_state(client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str, state: str) -> None:
    rollout_id = open_rollout(database, payments)
    execute(database, "UPDATE rollouts SET state = %s, version = 2 WHERE id = %s", (state, rollout_id))
    response = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["admin"], "If-Match": '"2"'})
    assert (response.status_code, response.json()["state"], response.json()["version"]) == (200, "promoted", 3)


def test_a_manual_halt_by_a_publisher(
    client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    rollout_id = open_rollout(database, payments)
    execute(database, "UPDATE rollouts SET gate_since = now() WHERE id = %s", (rollout_id,))
    editor = client.post(rollout_url(payments, rollout_id, "halt"), headers={**roles["editor"], "If-Match": '"1"'})
    assert (editor.status_code, editor.json()["required_role"]) == (403, "publisher")
    response = client.post(rollout_url(payments, rollout_id, "halt"), headers={**roles["publisher"], "If-Match": '"1"'})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["state"], body["version"], body["halted_by"], body["gate_since"], body["ended_at"]) == ("halted", 2, "pub", None, None)
    assert body["halt_reason"] == [{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}]
    assert rows(database, "SELECT state, version, halted_by, halt_reason, gate_since, ended_at, promoted_by, promoted_at FROM rollouts WHERE id = %s",
                (rollout_id,)) == [("halted", 2, "pub", [{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}], None, None, None, None)]
    [line] = [json.loads(x) for x in capsys.readouterr().err.splitlines() if '"rollout_state"' in x]
    assert {k: line[k] for k in ("set_id", "rollout_id", "from", "to", "reason")} == {
        "set_id": payments, "rollout_id": rollout_id, "from": "canary", "to": "halted", "reason": "manual",
    }
    again = client.post(rollout_url(payments, rollout_id, "halt"), headers={**roles["publisher"], "If-Match": '"2"'})
    assert (again.status_code, again.json()["code"]) == (409, "rollout_not_open")
    assert rows(database, "SELECT actor, result, details FROM audit_log WHERE action = 'rollout.halt' AND result = 'ok'") == [
        ("pub", "ok", {"rollout_id": rollout_id, "generation": 2, "previous_state": "canary", "state": "halted"}),
    ]
    # Held: only a newer publish, a rollback or a forced promotion ends it.
    forced = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["admin"], "If-Match": '"2"'})
    assert (forced.status_code, forced.json()["state"]) == (200, "promoted")


def test_promote_and_halt_answer_set_busy_while_the_rollout_row_is_locked(
    client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str
) -> None:
    rollout_id = open_rollout(database, payments)
    with psycopg.connect(database) as holder:
        holder.execute("SELECT 1 FROM rollouts WHERE id = %s FOR UPDATE", (rollout_id,))
        response = client.post(rollout_url(payments, rollout_id, "halt"), headers={**roles["publisher"], "If-Match": '"1"'})
        holder.rollback()
    assert (response.status_code, response.json()["code"], response.headers["Retry-After"]) == (503, "set_busy", "1")
    assert rows(database, "SELECT state FROM rollouts WHERE id = %s", (rollout_id,)) == [("canary",)]


@pytest.mark.parametrize("action,role", [("promote", "admin"), ("halt", "publisher")])
def test_set_busy_precedes_the_version_check(
    client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str, action: str, role: str
) -> None:
    rollout_id = open_rollout(database, payments)
    with psycopg.connect(database) as holder:
        holder.execute("SELECT 1 FROM rollouts WHERE id = %s FOR UPDATE", (rollout_id,))
        response = client.post(rollout_url(payments, rollout_id, action), headers={**roles[role], "If-Match": '"0"'})  # stale on purpose
        holder.rollback()
    assert (response.status_code, response.json()["code"], response.headers["Retry-After"]) == (503, "set_busy", "1")
    assert rows(database, "SELECT state, version FROM rollouts WHERE id = %s", (rollout_id,)) == [("canary", 1)]


def test_a_missing_if_match_is_428_even_for_a_malformed_or_unknown_id(
    client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str
) -> None:
    rollout_id = open_rollout(database, payments)
    for action, role in (("promote", "admin"), ("halt", "publisher")):
        for rid in ("not-a-uuid", "00000000-0000-0000-0000-000000000000", rollout_id):
            response = client.post(rollout_url(payments, rid, action), headers=roles[role])
            assert (response.status_code, response.json()["code"]) == (428, "precondition_required")
    assert rows(database, "SELECT state, version FROM rollouts WHERE id = %s", (rollout_id,)) == [("canary", 1)]


def test_an_admin_of_one_set_cannot_see_or_change_another_sets_rollout(
    client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str, token_for: Headers
) -> None:
    other = create_set(client, roles["admin"], "other")
    register_node(database, "o-a", other)
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'o-a'")
    publish_variants(client, roles, other, range(1, 2))
    [(foreign,)] = rows(database, "SELECT id::text FROM rollouts WHERE set_id = %s", (other,))
    padmin = token_for("padmin", "pay-admins")  # admin of `payments` only
    on_other = client.post(rollout_url(other, foreign, "promote"), headers={**padmin, "If-Match": '"1"'})
    assert (on_other.status_code, on_other.json()["code"]) == (403, "forbidden")
    assert client.get(rollout_url(other, foreign), headers=padmin).status_code == 403
    for action in ("promote", "halt"):
        response = client.post(rollout_url(payments, foreign, action), headers={**padmin, "If-Match": '"1"'})
        assert (response.status_code, response.json()["code"]) == (404, "rollout_not_found")
    assert client.get(rollout_url(payments, foreign), headers=padmin).status_code == 404
    assert rows(database, "SELECT state, version, promoted_by, halted_by, ended_at FROM rollouts WHERE id = %s", (foreign,)) == [
        ("canary", 1, None, None, None)
    ]
    assert rows(database, "SELECT state, version FROM rollouts WHERE id = %s", (open_rollout(database, payments),)) == [("canary", 1)]


def test_the_store_updates_only_the_named_set_and_expected_states(
    client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str
) -> None:
    other = create_set(client, roles["admin"], "other")
    rollout_id = open_rollout(database, payments)
    [(superseded,)] = rows(database, "SELECT id::text FROM rollouts WHERE set_id = %s AND state = 'promoted'", (payments,))
    publish_variants(client, roles, other, range(1, 2))
    [(foreign,)] = rows(database, "SELECT id::text FROM rollouts WHERE set_id = %s", (other,))
    execute(database, "UPDATE node_identities SET canary = false")
    sets = {"payments": UUID(payments), "other": UUID(other)}

    async def scenario() -> None:
        async with await psycopg.AsyncConnection.connect(database, row_factory=dict_row) as conn:
            expected = ("canary", "blocked")
            for call in (
                rollouts_store.promote(conn, sets["other"], UUID(rollout_id), "x", expected),  # another set's id
                rollouts_store.halt(conn, sets["other"], UUID(rollout_id), "x", [], expected),
                rollouts_store.promote(conn, sets["payments"], UUID(superseded), "x", expected),  # a state not expected
                rollouts_store.halt(conn, sets["payments"], UUID(superseded), "x", [], expected),
                rollouts_store.set_state(conn, sets["payments"], UUID(rollout_id), "blocked", ("blocked",)),
                rollouts_store.set_state(conn, sets["other"], UUID(rollout_id), "blocked", ("canary",)),
            ):
                with pytest.raises(rollouts_store.RolloutNotUpdated):
                    await call
                await conn.rollback()
            await rollouts_store.set_state(conn, sets["payments"], UUID(rollout_id), "blocked", ("canary",))
            await conn.commit()

    asyncio.run(scenario())
    assert rows(database, "SELECT state, version FROM rollouts WHERE id = %s", (rollout_id,)) == [("blocked", 2)]
    assert rows(database, "SELECT state, version FROM rollouts WHERE id = %s", (superseded,)) == [("promoted", 1)]
    assert rows(database, "SELECT state, version FROM rollouts WHERE id = %s", (foreign,)) == [("promoted", 1)]


def test_promote_and_halt_race_has_exactly_one_winner(
    client: TestClient, make_app: Callable[..., FastAPI], roles: dict[str, dict[str, str]], payments: str, database: str
) -> None:
    """Eight rounds, each on a fresh canary rollout: promote and halt with the same If-Match from one event loop (two apps),
    released together by a barrier. The row lock decides: one 200, one 412, one `ok` audit row, one version step."""
    winners = []
    for round_number in range(8):
        publish_variants(client, roles, payments, range(3 + round_number, 4 + round_number))
        rollout_id = open_rollout(database, payments)
        requests = [
            ("promote", "POST", rollout_url(payments, rollout_id, "promote"), roles["admin"], {}, '"1"'),
            ("halt", "POST", rollout_url(payments, rollout_id, "halt"), roles["publisher"], {}, '"1"'),
        ]
        if round_number % 2:
            requests.reverse()
        responses = race(make_app, [request[1:] for request in requests])
        by_action = {request[0]: response for request, response in zip(requests, responses, strict=True)}
        statuses = {action: response.status_code for action, response in by_action.items()}
        assert sorted(statuses.values()) == [200, 412], (round_number, [r.text for r in responses])
        [winner] = [action for action, status in statuses.items() if status == 200]
        [loser] = [action for action, status in statuses.items() if status == 412]
        assert (by_action[loser].json()["code"], by_action[loser].headers["ETag"]) == ("version_conflict", '"2"')
        assert by_action[winner].headers["ETag"] == '"2"'
        expected_state = {"promote": "promoted", "halt": "halted"}[winner]
        assert rows(database, "SELECT state, version FROM rollouts WHERE id = %s", (rollout_id,)) == [(expected_state, 2)]
        assert rows(database, "SELECT action FROM audit_log WHERE result = 'ok' AND action IN ('rollout.promote', 'rollout.halt') "
                              "AND details->>'rollout_id' = %s", (rollout_id,)) == [(f"rollout.{winner}",)]
        assert rows(database, "SELECT count(*) FROM audit_log WHERE result <> 'ok' AND action IN ('rollout.promote', 'rollout.halt') "
                              "AND details->>'rollout_id' = %s", (rollout_id,)) == [(1,)]
        winners.append(winner)
    assert len(winners) == 8  # either order is legitimate; the lock, not timing, decides which one wins each round


def test_an_error_row_does_not_claim_a_state_that_rolled_back(
    make_client: Callable[..., TestClient], roles: dict[str, dict[str, str]], payments: str, database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway_control import rollouts as rollouts_module

    async def failing(*_: Any) -> dict[str, Any]:
        raise RuntimeError("boom")

    rollout_id = open_rollout(database, payments)
    monkeypatch.setattr(rollouts_module, "detail_json", failing)
    response = make_client(raise_server_exceptions=False).post(
        rollout_url(payments, rollout_id, "halt"), headers={**roles["publisher"], "If-Match": '"1"'}
    )
    assert response.status_code == 500
    assert rows(database, "SELECT state, version FROM rollouts WHERE id = %s", (rollout_id,)) == [("canary", 1)]
    assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'rollout.halt'") == [
        ("error", {"rollout_id": rollout_id, "problem_code": "internal"}),
    ]


def test_a_forced_promotion_of_a_revoked_pin_is_refused(
    client: TestClient, roles: dict[str, dict[str, str]], database: str, payments: str
) -> None:
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    execute(
        database,
        """INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256)
           SELECT set_id, 2, secret_id, version, sha256 FROM secret_versions WHERE set_id = %s""",
        (payments,),
    )
    execute(database, "UPDATE secret_versions SET revoked_at = now(), revoked_by = 'tester' WHERE set_id = %s", (payments,))
    [(rollout_id, version)] = rows(database, "SELECT id, version FROM rollouts WHERE set_id = %s AND state = 'canary'", (payments,))
    response = client.post(rollout_url(payments, str(rollout_id), "promote"), headers={**roles["admin"], "If-Match": f'"{version}"'})
    assert (response.status_code, response.json()["code"]) == (409, "secret_revoked")
    assert rows(database, "SELECT state FROM rollouts WHERE id = %s", (rollout_id,)) == [("canary",)]
