"""Rollback (C3 spec §5, §16.4): old content republished as a new generation, re-validated with the
running gatewayd, to every node at once; the draft untouched unless `reset_draft` is asked."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from conftest import create_set, example_document, execute, publish, put_draft, register_node, rows, validate
from fastapi.testclient import TestClient

from gateway_control.store.drafts import canonical_bytes
from gateway_control.validate import GatewaydRunner


@pytest.fixture
def roles(token_for: Callable[..., dict[str, str]]) -> dict[str, dict[str, str]]:
    return {
        "admin": token_for("root", "gc-admins"),
        "editor": token_for("ed", "gc-editors"),
        "publisher": token_for("pub", "gc-publishers"),
    }


def variant(n: int) -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = f"variant-{n}"
    return document


def sha_of(document: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(document)).hexdigest()


def rollback(client: TestClient, headers: dict[str, str], set_id: str, generation: int, body: dict[str, Any]) -> httpx2.Response:
    return client.post(f"/api/v1/deployment-sets/{set_id}/rollback", json=body, headers={**headers, "If-Match": f'"{generation}"'})


def set_limit(client: TestClient, roles: dict[str, dict[str, str]], set_id: str, limit: int | None) -> None:
    current = client.get(f"/api/v1/deployment-sets/{set_id}/policy", headers=roles["admin"])
    response = client.put(f"/api/v1/deployment-sets/{set_id}/policy", json={"canary_soak_seconds": 0, "max_stale_seconds": limit},
                          headers={**roles["admin"], "If-Match": current.headers["ETag"]})
    assert response.status_code == 200, response.text


def published(client: TestClient, roles: dict[str, dict[str, str]], set_id: str, count: int) -> int:
    """Publishes variant(1) .. variant(count) as generations 1 .. count; returns the draft version."""
    version = 0
    for n in range(1, count + 1):
        response = put_draft(client, roles["editor"], set_id, variant(n), version)
        version = response.json()["version"]
        assert validate(client, roles["editor"], set_id).json()["valid"] is True
        assert publish(client, roles["publisher"], set_id, n - 1, version).status_code == 201
    return version


def nothing_changed(database: str, generations: int) -> bool:
    return rows(database, """SELECT (SELECT max(generation) FROM revisions), (SELECT count(*) FROM outbox),
                                    (SELECT count(*) FROM audit_log WHERE action = 'revision.rollback' AND result = 'ok')""") == [
        (generations, generations, 0)
    ]


def test_rollback_republishes_old_content_as_a_new_generation_to_every_node(
    client: TestClient, roles: dict[str, dict[str, str]], database: str
) -> None:
    set_id = create_set(client, roles["admin"])
    set_limit(client, roles, set_id, 1800)
    published(client, roles, set_id, 2)
    register_node(database, "edge-c", set_id)
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-c'")
    draft_version = published_third(client, roles, set_id)
    # The canary of g3 was halted; a rollback supersedes it.
    execute(database, "UPDATE rollouts SET state = 'halted', version = version + 1 WHERE target_generation = 3")
    [(halted_id,)] = rows(database, "SELECT id::text FROM rollouts WHERE target_generation = 3")
    set_limit(client, roles, set_id, 3600)

    response = rollback(client, roles["publisher"], set_id, 3, {"generation": 1})
    assert response.status_code == 201, response.text
    assert (response.headers["Location"], response.headers["ETag"]) == (f"/api/v1/deployment-sets/{set_id}/revisions/4", '"4"')
    body = response.json()
    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts WHERE target_generation = 4")
    assert {k: body[k] for k in ("generation", "content_sha256", "kind", "rollback_of", "max_stale_seconds", "draft_version", "published_by")} == {
        "generation": 4, "content_sha256": sha_of(variant(1)), "kind": "rollback", "rollback_of": 1,
        "max_stale_seconds": 3600, "draft_version": 1, "published_by": "pub",
    }
    assert body["rollout"] == {"id": rollout_id, "mode": "immediate", "state": "promoted"}
    assert body["draft_differs"] is True
    assert rows(database, "SELECT generation, kind, rollback_of, max_stale_seconds FROM revisions ORDER BY generation") == [
        (1, "publish", None, 1800), (2, "publish", None, 1800), (3, "publish", None, 1800), (4, "rollback", 1, 3600),
    ]
    assert rows(database, "SELECT target_generation, baseline_generation, mode, state, cohort, promoted_by FROM rollouts ORDER BY 1") == [
        (1, None, "immediate", "promoted", [], "pub"),
        (2, 1, "immediate", "promoted", [], "pub"),
        (3, 2, "canary", "superseded", ["edge-c"], None),
        (4, 2, "immediate", "promoted", [], "pub"),
    ]
    assert rows(database, "SELECT version, document IS NOT NULL FROM drafts WHERE set_id = %s", (set_id,)) == [(draft_version, True)]
    assert rows(database, "SELECT generation FROM outbox ORDER BY id") == [(1,), (2,), (3,), (4,)]
    assert rows(database, "SELECT actor, role, result, details FROM audit_log WHERE action = 'revision.rollback'") == [
        ("pub", "publisher", "ok", {
            "generation": 4, "rollback_of": 1, "content_sha256": sha_of(variant(1)), "reset_draft": False,
            "rollout_id": rollout_id, "superseded_rollout_id": halted_id,
        })
    ]
    listed = client.get(f"/api/v1/deployment-sets/{set_id}/revisions", headers=roles["editor"]).json()["items"]
    assert [(r["generation"], r["kind"], r["rollback_of"]) for r in listed] == [(4, "rollback", 1), (3, "publish", None), (2, "publish", None), (1, "publish", None)]


def published_third(client: TestClient, roles: dict[str, dict[str, str]], set_id: str) -> int:
    response = put_draft(client, roles["editor"], set_id, variant(3), 2)
    version = response.json()["version"]
    assert validate(client, roles["editor"], set_id).json()["valid"] is True
    assert publish(client, roles["publisher"], set_id, 2, version).json()["rollout"]["state"] == "canary"
    return version


def test_reset_draft_sets_the_draft_to_the_rolled_back_content(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = published(client, roles, set_id, 2)
    stale = rollback(client, roles["publisher"], set_id, 2, {"generation": 1, "reset_draft": True, "draft_version": version - 1})
    assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "version_conflict", f'"{version}"')
    assert nothing_changed(database, 2)
    assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'revision.rollback'") == [
        ("conflict", {"rollback_of": 1, "reset_draft": True, "draft_version": version - 1, "content_sha256": sha_of(variant(1)),
                      "problem_code": "version_conflict"})
    ]

    response = rollback(client, roles["publisher"], set_id, 2, {"generation": 1, "reset_draft": True, "draft_version": version})
    assert response.status_code == 201, response.text
    assert response.json()["draft_differs"] is False
    draft = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=roles["editor"])
    assert (draft.json()["version"], draft.json()["document"], draft.json()["content_sha256"]) == (version + 1, variant(1), sha_of(variant(1)))
    assert draft.json()["updated_by"] == "pub"
    [(details,)] = rows(database, "SELECT details FROM audit_log WHERE action = 'revision.rollback' AND result = 'ok'")
    assert (details["reset_draft"], details["draft_version"], details["generation"]) == (True, version, 3)


def test_rollback_refusals(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    same = rollback(client, roles["publisher"], set_id, 2, {"generation": 2})
    assert (same.status_code, same.json()["code"]) == (409, "no_changes")
    stale = rollback(client, roles["publisher"], set_id, 1, {"generation": 1})
    assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "generation_conflict", '"2"')
    missing = client.post(f"/api/v1/deployment-sets/{set_id}/rollback", json={"generation": 1}, headers=roles["publisher"])
    assert (missing.status_code, missing.json()["code"]) == (428, "precondition_required")
    editor = rollback(client, roles["editor"], set_id, 2, {"generation": 1})
    assert (editor.status_code, editor.json()["code"], editor.json()["required_role"]) == (403, "forbidden", "publisher")
    unknown = rollback(client, roles["publisher"], set_id, 2, {"generation": 9})
    assert (unknown.status_code, unknown.json()["code"]) == (404, "revision_not_found")
    assert nothing_changed(database, 2)
    assert rows(database, "SELECT actor, result, details->>'problem_code' FROM audit_log WHERE action = 'revision.rollback' ORDER BY id") == [
        ("pub", "conflict", "no_changes"), ("pub", "conflict", "generation_conflict"), ("pub", "conflict", "precondition_required"),
        ("ed", "denied", "forbidden"),
    ]


@pytest.mark.parametrize(
    ("body", "pointer"),
    [
        ({}, "/generation"),
        ({"generation": 0}, "/generation"),
        ({"generation": "1"}, "/generation"),
        ({"generation": 1, "reset_draft": "true"}, "/reset_draft"),
        ({"generation": 1, "reset_draft": True}, "/draft_version"),
        ({"generation": 1, "draft_version": 2}, "/draft_version"),
        ({"generation": 1, "reset_draft": False, "draft_version": 2}, "/draft_version"),
        ({"generation": 1, "rollout": {"mode": "canary"}}, "/rollout"),
    ],
)
def test_the_body_is_strict(client: TestClient, roles: dict[str, dict[str, str]], body: dict[str, Any], pointer: str) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 1)
    response = rollback(client, roles["publisher"], set_id, 1, body)
    assert (response.status_code, response.json()["code"]) == (422, "request_invalid")
    assert [e["pointer"] for e in response.json()["errors"]] == [pointer]


def counting_gatewayd(fake_gatewayd: Callable[[str], Path], calls: Path, *, valid: bool) -> GatewaydRunner:
    """A fake gatewayd that appends a line to `calls` per check and answers valid or invalid."""
    verdict = "print(json.dumps({'valid': True}))" if valid else (
        "print(json.dumps({'valid': False, 'errors': [{'code': 'ROUTE_INVALID', 'pointer': '/spec/routes/0', 'message': 'bad route'}]}))\n"
        "sys.exit(1)"
    )
    return GatewaydRunner(fake_gatewayd(f"open({str(calls)!r}, 'a').write('check\\n')\n{verdict}"))


def test_content_the_running_gatewayd_rejects_is_revision_invalid(
    client: TestClient, make_client: Callable[..., TestClient], fake_gatewayd: Callable[[str], Path],
    roles: dict[str, dict[str, str]], database: str, tmp_path: Path,
) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    calls = tmp_path / "calls"
    upgraded = make_client(runner=counting_gatewayd(fake_gatewayd, calls, valid=False))
    for _ in range(2):  # the second answer comes from the stored result
        response = rollback(upgraded, roles["publisher"], set_id, 2, {"generation": 1})
        assert (response.status_code, response.json()["code"]) == (422, "revision_invalid")
        assert response.json()["errors"] == [{"code": "ROUTE_INVALID", "pointer": "/spec/routes/0", "message": "bad route"}]
    assert calls.read_text() == "check\n"
    assert rows(database, "SELECT valid FROM validations WHERE content_sha256 = %s AND gatewayd_version = 'gatewayd fake'",
                (bytes.fromhex(sha_of(variant(1))),)) == [(False,)]
    assert nothing_changed(database, 2)
    assert rows(database, "SELECT actor, result, details FROM audit_log WHERE action = 'revision.rollback' ORDER BY id") == [
        ("pub", "invalid", {"rollback_of": 1, "reset_draft": False, "content_sha256": sha_of(variant(1)), "valid": False,
                            "error_count": 1, "error_codes": ["ROUTE_INVALID"]}),
    ] * 2


def test_content_never_validated_with_the_running_gatewayd_is_checked_once(
    client: TestClient, make_client: Callable[..., TestClient], fake_gatewayd: Callable[[str], Path],
    roles: dict[str, dict[str, str]], database: str, tmp_path: Path,
) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    calls = tmp_path / "calls"
    upgraded = make_client(runner=counting_gatewayd(fake_gatewayd, calls, valid=True))
    assert rollback(upgraded, roles["publisher"], set_id, 2, {"generation": 1}).status_code == 201
    assert calls.read_text() == "check\n"
    assert rows(database, "SELECT valid FROM validations WHERE content_sha256 = %s AND gatewayd_version = 'gatewayd fake'",
                (bytes.fromhex(sha_of(variant(1))),)) == [(True,)]
    assert rollback(upgraded, roles["publisher"], set_id, 3, {"generation": 2}).status_code == 201
    assert rollback(upgraded, roles["publisher"], set_id, 4, {"generation": 3}).status_code == 201  # g3 holds g1's content
    assert calls.read_text() == "check\ncheck\n"
    assert rows(database, "SELECT generation, rollback_of FROM revisions ORDER BY generation") == [(1, None), (2, None), (3, 1), (4, 2), (5, 3)]


def test_a_gatewayd_failure_is_audited(
    client: TestClient, make_client: Callable[..., TestClient], fake_gatewayd: Callable[[str], Path],
    roles: dict[str, dict[str, str]], database: str,
) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    broken = make_client(runner=GatewaydRunner(fake_gatewayd("sys.exit(3)")))
    response = rollback(broken, roles["publisher"], set_id, 2, {"generation": 1})
    assert (response.status_code, response.json()["code"]) == (502, "gatewayd_failed")
    assert rows(database, "SELECT result, details->>'problem_code' FROM audit_log WHERE action = 'revision.rollback'") == [("error", "gatewayd_failed")]
    assert nothing_changed(database, 2)
