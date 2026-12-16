"""Rollback (C3 spec §5, §16.4): old content republished as a new generation, re-validated with the
running gatewayd, to every node at once; the draft untouched unless `reset_draft` is asked."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from conftest import BASE_URL, create_set, example_document, execute, publish, put_draft, register_node, rows, validate
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway_control import publish as publish_module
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


def published(client: TestClient, roles: dict[str, dict[str, str]], set_id: str, count: int, offset: int = 0) -> int:
    """Publishes variant(offset + 1) .. variant(offset + count) as generations 1 .. count; returns the draft version."""
    version = 0
    for n in range(1, count + 1):
        response = put_draft(client, roles["editor"], set_id, variant(offset + n), version)
        version = response.json()["version"]
        assert validate(client, roles["editor"], set_id).json()["valid"] is True
        assert publish(client, roles["publisher"], set_id, n - 1, version).status_code == 201
    return version


def snapshot(database: str) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Every rollout (state, version, gate and end included) and every draft, as the database holds them."""
    return (
        rows(database, "SELECT id::text, set_id::text, target_generation, state, version, gate_since, ended_at FROM rollouts ORDER BY set_id, target_generation"),
        rows(database, "SELECT set_id::text, version, document, updated_by, updated_at FROM drafts ORDER BY set_id"),
    )


def nothing_changed(database: str, generations: int, before: tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]) -> bool:
    """No revision, outbox row or `ok` audit row was added, and the rollouts and drafts are as `before` (a
    `snapshot` taken before the refused call): no rollout superseded, no draft reset."""
    return snapshot(database) == before and rows(database, """SELECT (SELECT max(generation) FROM revisions), (SELECT count(*) FROM outbox),
                                    (SELECT count(*) FROM rollouts),
                                    (SELECT count(*) FROM audit_log WHERE action = 'revision.rollback' AND result = 'ok')""") == [
        (generations, generations, generations, 0)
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

    response = rollback(client, roles["admin"], set_id, 3, {"generation": 1})
    assert response.status_code == 201, response.text
    assert (response.headers["Location"], response.headers["ETag"]) == (f"/api/v1/deployment-sets/{set_id}/revisions/4", '"4"')
    body = response.json()
    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts WHERE target_generation = 4")
    assert {k: body[k] for k in ("generation", "content_sha256", "kind", "rollback_of", "max_stale_seconds", "draft_version", "published_by")} == {
        "generation": 4, "content_sha256": sha_of(variant(1)), "kind": "rollback", "rollback_of": 1,
        "max_stale_seconds": 3600, "draft_version": 1, "published_by": "root",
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
        (4, 2, "immediate", "promoted", [], "root"),
    ]
    assert rows(database, "SELECT version, document IS NOT NULL FROM drafts WHERE set_id = %s", (set_id,)) == [(draft_version, True)]
    assert rows(database, "SELECT generation FROM outbox ORDER BY id") == [(1,), (2,), (3,), (4,)]
    assert rows(database, "SELECT actor, role, result, details FROM audit_log WHERE action = 'revision.rollback'") == [
        ("root", "admin", "ok", {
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
    before = snapshot(database)
    stale = rollback(client, roles["admin"], set_id, 2, {"generation": 1, "reset_draft": True, "draft_version": version - 1})
    assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "version_conflict", f'"{version}"')
    assert nothing_changed(database, 2, before)
    assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'revision.rollback'") == [
        ("conflict", {"rollback_of": 1, "reset_draft": True, "draft_version": version - 1, "content_sha256": sha_of(variant(1)),
                      "problem_code": "version_conflict"})
    ]

    response = rollback(client, roles["admin"], set_id, 2, {"generation": 1, "reset_draft": True, "draft_version": version})
    assert response.status_code == 201, response.text
    assert response.json()["draft_differs"] is False
    draft = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=roles["editor"])
    assert (draft.json()["version"], draft.json()["document"], draft.json()["content_sha256"]) == (version + 1, variant(1), sha_of(variant(1)))
    assert draft.json()["updated_by"] == "root"
    [(details,)] = rows(database, "SELECT details FROM audit_log WHERE action = 'revision.rollback' AND result = 'ok'")
    assert (details["reset_draft"], details["draft_version"], details["generation"]) == (True, version, 3)


def test_rollback_needs_the_admin_role(client: TestClient, roles: dict[str, dict[str, str]], database: str, token_for: Callable[..., dict[str, str]]) -> None:
    """Owner decision 2026-12-16: a rollback skips the canary, so it is an admin's power, as `immediate` is."""
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    before = snapshot(database)
    for role in ("publisher", "editor", "viewer"):
        headers = roles[role] if role in roles else token_for("vic", "pay-viewers")  # viewer: a mapped group of the set
        response = rollback(client, headers, set_id, 2, {"generation": 1})
        assert (response.status_code, response.json()["code"], response.json()["required_role"]) == (403, "forbidden", "admin"), role
        assert nothing_changed(database, 2, before), role
    assert rows(database, "SELECT max(generation) FROM revisions") == [(2,)]
    assert rows(database, "SELECT actor, role, result, set_id::text, details FROM audit_log WHERE action = 'revision.rollback' ORDER BY id") == [
        ("pub", "publisher", "denied", set_id, {"problem_code": "forbidden"}),
        ("ed", "editor", "denied", set_id, {"problem_code": "forbidden"}),
        ("vic", "viewer", "denied", set_id, {"problem_code": "forbidden"}),
    ]
    assert rollback(client, roles["admin"], set_id, 2, {"generation": 1}).status_code == 201


def revisions_of(database: str) -> list[tuple[Any, ...]]:
    return rows(database, "SELECT generation, kind, rollback_of, max_stale_seconds FROM revisions ORDER BY generation")


def test_a_changed_staleness_limit_lets_unchanged_content_be_published(
    client: TestClient, roles: dict[str, dict[str, str]], database: str
) -> None:
    """I2: the limit lives on the revision outside `content_sha256`, so a policy change alone is a change
    to publish. `no_changes` stays for equal content AND equal limit, in both directions."""
    set_id = create_set(client, roles["admin"])
    register_node(database, "edge-c", set_id)
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-c'")
    version = published(client, roles, set_id, 1)
    drafts_before = rows(database, "SELECT version, document FROM drafts")
    again = publish(client, roles["publisher"], set_id, 1, version)
    assert (again.status_code, again.json()["code"]) == (409, "no_changes"), "equal content, equal (no) limit"

    set_limit(client, roles, set_id, 1800)
    limited = publish(client, roles["publisher"], set_id, 1, version)
    assert limited.status_code == 201, limited.text
    body = limited.json()
    assert (body["generation"], body["kind"], body["rollback_of"], body["max_stale_seconds"], body["content_sha256"]) == (
        2, "publish", None, 1800, sha_of(variant(1)))
    assert body["rollout"]["mode"] == "canary" and body["rollout"]["state"] == "canary", "the normal publish: the canary node gets it first"
    assert rows(database, "SELECT target_generation, baseline_generation, state, cardinality(cohort) FROM rollouts ORDER BY 1") == [
        (1, None, "superseded", 1), (2, None, "canary", 1)
    ]
    assert rows(database, "SELECT generation FROM outbox ORDER BY generation") == [(1,), (2,)]
    assert rows(database, "SELECT version, document FROM drafts") == drafts_before, "the draft is untouched"
    assert rows(database, "SELECT details->>'generation', details->>'content_sha256' FROM audit_log WHERE action = 'revision.publish' AND result = 'ok' ORDER BY id") == [
        ("1", sha_of(variant(1))), ("2", sha_of(variant(1))),
    ]
    repeated = publish(client, roles["publisher"], set_id, 2, version)
    assert (repeated.status_code, repeated.json()["code"]) == (409, "no_changes"), "equal content and equal limit"

    set_limit(client, roles, set_id, None)  # PUT policy null
    cleared = publish(client, roles["publisher"], set_id, 2, version)
    assert cleared.status_code == 201, cleared.text
    assert (cleared.json()["generation"], cleared.json()["max_stale_seconds"]) == (3, None)
    assert revisions_of(database) == [(1, "publish", None, None), (2, "publish", None, 1800), (3, "publish", None, None)]
    assert rows(database, "SELECT generation FROM outbox ORDER BY generation") == [(1,), (2,), (3,)]
    assert publish(client, roles["publisher"], set_id, 3, version).json()["code"] == "no_changes"
    assert rows(database, "SELECT count(*) FROM rollouts WHERE state IN ('canary', 'blocked', 'halted')") == [(1,)]


def test_a_changed_staleness_limit_lets_a_rollback_to_the_current_content_succeed(
    client: TestClient, roles: dict[str, dict[str, str]], database: str
) -> None:
    set_id = create_set(client, roles["admin"])
    version = published(client, roles, set_id, 2)
    drafts_before = rows(database, "SELECT version, document FROM drafts")
    assert rollback(client, roles["admin"], set_id, 2, {"generation": 2}).json()["code"] == "no_changes"

    set_limit(client, roles, set_id, 1800)
    limited = rollback(client, roles["admin"], set_id, 2, {"generation": 2})
    assert limited.status_code == 201, limited.text
    body = limited.json()
    assert (body["generation"], body["kind"], body["rollback_of"], body["max_stale_seconds"], body["content_sha256"]) == (
        3, "rollback", 2, 1800, sha_of(variant(2)))
    assert body["rollout"]["mode"] == "immediate" and body["rollout"]["state"] == "promoted"
    assert rows(database, "SELECT version, document FROM drafts") == drafts_before, "the draft is untouched without reset_draft"
    assert rows(database, "SELECT generation FROM outbox ORDER BY generation") == [(1,), (2,), (3,)]
    assert rows(database, "SELECT details->>'rollback_of', details->>'generation' FROM audit_log WHERE action = 'revision.rollback' AND result = 'ok'") == [("2", "3")]
    again = rollback(client, roles["admin"], set_id, 3, {"generation": 2})
    assert (again.status_code, again.json()["code"]) == (409, "no_changes"), "equal content and equal limit"
    assert rollback(client, roles["admin"], set_id, 3, {"generation": 3}).json()["code"] == "no_changes"

    set_limit(client, roles, set_id, None)  # PUT policy null
    cleared = rollback(client, roles["admin"], set_id, 3, {"generation": 3, "reset_draft": True, "draft_version": version})
    assert cleared.status_code == 201, cleared.text
    assert (cleared.json()["generation"], cleared.json()["rollback_of"], cleared.json()["max_stale_seconds"]) == (4, 3, None)
    assert revisions_of(database) == [
        (1, "publish", None, None), (2, "publish", None, None), (3, "rollback", 2, 1800), (4, "rollback", 3, None),
    ]
    assert rows(database, "SELECT target_generation, state FROM rollouts ORDER BY 1") == [(1, "promoted"), (2, "promoted"), (3, "promoted"), (4, "promoted")]


def test_rollback_refusals(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    before = snapshot(database)
    same = rollback(client, roles["admin"], set_id, 2, {"generation": 2})
    assert (same.status_code, same.json()["code"]) == (409, "no_changes")
    stale = rollback(client, roles["admin"], set_id, 1, {"generation": 1})
    assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "generation_conflict", '"2"')
    missing = client.post(f"/api/v1/deployment-sets/{set_id}/rollback", json={"generation": 1}, headers=roles["admin"])
    assert (missing.status_code, missing.json()["code"]) == (428, "precondition_required")
    editor = rollback(client, roles["editor"], set_id, 2, {"generation": 1})
    assert (editor.status_code, editor.json()["code"], editor.json()["required_role"]) == (403, "forbidden", "admin")
    unknown = rollback(client, roles["admin"], set_id, 2, {"generation": 9})
    assert (unknown.status_code, unknown.json()["code"]) == (404, "revision_not_found")
    assert nothing_changed(database, 2, before)
    assert rows(database, "SELECT actor, result, details->>'problem_code' FROM audit_log WHERE action = 'revision.rollback' ORDER BY id") == [
        ("root", "conflict", "no_changes"), ("root", "conflict", "generation_conflict"), ("root", "conflict", "precondition_required"),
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
    response = rollback(client, roles["admin"], set_id, 1, body)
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
    before = snapshot(database)
    for _ in range(2):  # the second answer comes from the stored result
        response = rollback(upgraded, roles["admin"], set_id, 2, {"generation": 1})
        assert (response.status_code, response.json()["code"]) == (422, "revision_invalid")
        assert response.json()["errors"] == [{"code": "ROUTE_INVALID", "pointer": "/spec/routes/0", "message": "bad route"}]
    assert calls.read_text() == "check\n"
    assert rows(database, "SELECT valid FROM validations WHERE content_sha256 = %s AND gatewayd_version = 'gatewayd fake'",
                (bytes.fromhex(sha_of(variant(1))),)) == [(False,)]
    assert nothing_changed(database, 2, before)
    assert rows(database, "SELECT actor, result, details FROM audit_log WHERE action = 'revision.rollback' ORDER BY id") == [
        ("root", "invalid", {"rollback_of": 1, "reset_draft": False, "content_sha256": sha_of(variant(1)), "valid": False,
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
    assert rollback(upgraded, roles["admin"], set_id, 2, {"generation": 1}).status_code == 201
    assert calls.read_text() == "check\n"
    assert rows(database, "SELECT valid FROM validations WHERE content_sha256 = %s AND gatewayd_version = 'gatewayd fake'",
                (bytes.fromhex(sha_of(variant(1))),)) == [(True,)]
    assert rollback(upgraded, roles["admin"], set_id, 3, {"generation": 2}).status_code == 201
    assert rollback(upgraded, roles["admin"], set_id, 4, {"generation": 3}).status_code == 201  # g3 holds g1's content
    assert calls.read_text() == "check\ncheck\n"
    assert rows(database, "SELECT generation, rollback_of FROM revisions ORDER BY generation") == [(1, None), (2, None), (3, 1), (4, 2), (5, 3)]


def test_a_gatewayd_failure_is_audited(
    client: TestClient, make_client: Callable[..., TestClient], fake_gatewayd: Callable[[str], Path],
    roles: dict[str, dict[str, str]], database: str,
) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    broken = make_client(runner=GatewaydRunner(fake_gatewayd("sys.exit(3)")))
    before = snapshot(database)
    response = rollback(broken, roles["admin"], set_id, 2, {"generation": 1})
    assert (response.status_code, response.json()["code"]) == (502, "gatewayd_failed")
    assert rows(database, "SELECT result, details->>'problem_code' FROM audit_log WHERE action = 'revision.rollback'") == [("error", "gatewayd_failed")]
    assert nothing_changed(database, 2, before)


def test_a_validation_flipped_between_the_check_and_the_lock_is_not_validated(
    client: TestClient, roles: dict[str, dict[str, str]], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-check under the set lock (409 `not_validated`) is the only guard against an invalid
    revision reaching the insert when a re-validation lands after the check and before the lock."""
    set_id = create_set(client, roles["admin"])
    set_limit(client, roles, set_id, 1800)
    version = published(client, roles, set_id, 2)
    original = publish_module._validation_for

    async def flip(services: Any, entry: Any, target_set: Any, revision: Any) -> Any:
        result = await original(services, entry, target_set, revision)
        execute(database, "UPDATE validations SET valid = false, errors = '[]' WHERE content_sha256 = %s", (revision.content_sha256,))
        return result

    monkeypatch.setattr(publish_module, "_validation_for", flip)
    before = snapshot(database)
    response = rollback(client, roles["admin"], set_id, 2, {"generation": 1, "reset_draft": True, "draft_version": version})
    assert (response.status_code, response.json()["code"]) == (409, "not_validated")
    assert nothing_changed(database, 2, before)
    assert rows(database, "SELECT version FROM drafts WHERE set_id = %s", (set_id,)) == [(version,)]
    assert rows(database, "SELECT result, details->>'problem_code' FROM audit_log WHERE action = 'revision.rollback'") == [("conflict", "not_validated")]


def test_a_revision_of_another_set_is_not_found_and_a_foreign_admin_is_forbidden(
    client: TestClient, roles: dict[str, dict[str, str]], database: str, token_for: Callable[..., dict[str, str]]
) -> None:
    set_a = create_set(client, roles["admin"], "set-a")
    set_b = create_set(client, roles["admin"], "set-b")
    version_a = published(client, roles, set_a, 2)
    published(client, roles, set_b, 4, offset=30)  # generations 3 and 4 exist only in set B
    before = snapshot(database)
    revisions_before = rows(database, "SELECT set_id::text, generation FROM revisions ORDER BY 1, 2")
    for body in ({"generation": 3}, {"generation": 4, "reset_draft": True, "draft_version": version_a}):
        response = rollback(client, roles["admin"], set_a, 2, body)
        assert (response.status_code, response.json()["code"]) == (404, "revision_not_found"), body
    assert rows(database, "SELECT set_id::text, generation FROM revisions ORDER BY 1, 2") == revisions_before
    assert snapshot(database) == before
    assert rows(database, "SELECT count(*) FROM outbox") == [(6,)]
    assert rows(database, "SELECT count(*) FROM audit_log WHERE action = 'revision.rollback'") == [(0,)]  # a 404 is not audited

    # An admin of set B only is a bystander on set A.
    alice = token_for("alice")
    assigned = client.put("/api/v1/role-assignments", json={"subject": "alice", "set_id": set_b, "role": "admin"}, headers=roles["admin"])
    assert assigned.status_code == 200, assigned.text
    denied = rollback(client, alice, set_a, 2, {"generation": 1})
    assert (denied.status_code, denied.json()["code"], denied.json()["required_role"]) == (403, "forbidden", "admin")
    assert rows(database, "SELECT max(generation) FROM revisions WHERE set_id = %s", (set_a,)) == [(2,)]
    own = rollback(client, alice, set_b, 4, {"generation": 1})  # the same admin on her own set works
    assert (own.status_code, own.json()["rollback_of"]) == (201, 1)
    assert own.json()["content_sha256"] == sha_of(variant(31))
    assert rows(database, "SELECT max(generation) FROM revisions WHERE set_id = %s", (set_a,)) == [(2,)]


def fresh_roles(token_for: Callable[..., dict[str, str]]) -> dict[str, dict[str, str]]:
    return {"editor": token_for("ed", "gc-editors"), "publisher": token_for("pub", "gc-publishers"), "admin": token_for("root", "gc-admins")}


def race(make_app: Callable[..., FastAPI], requests: list[tuple[str, str, dict[str, str], dict[str, Any], str]]) -> list[httpx2.Response]:
    """Sends the requests concurrently from ONE event loop, each through its own app (own pool and lifespan), released
    together by an `asyncio.Barrier` once every app has started; no sleeps, no threads. One loop on one thread keeps
    `warnings.catch_warnings()` (which FastAPI and pydantic use per request, and which is not thread-safe) away from
    the `filterwarnings = error` setting; the requests still overlap at the database round trips, so the row lock
    decides. Returns the responses in request order."""
    apps = [make_app() for _ in requests]

    async def scenario() -> list[httpx2.Response]:
        barrier = asyncio.Barrier(len(requests))

        async def send(http: httpx2.AsyncClient, request: tuple[str, str, dict[str, str], dict[str, Any], str]) -> httpx2.Response:
            method, path, headers, body, if_match = request
            await barrier.wait()
            return await http.request(method, path, json=body, headers={**headers, "If-Match": if_match})

        async with contextlib.AsyncExitStack() as stack:
            clients = []
            for app in apps:
                await stack.enter_async_context(app.router.lifespan_context(app))
                clients.append(await stack.enter_async_context(
                    httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE_URL)))
            async with asyncio.timeout(120):
                return list(await asyncio.gather(*(send(http, request) for http, request in zip(clients, requests, strict=True))))

    return asyncio.run(scenario())


def assert_set_invariants(database: str, set_id: str) -> None:
    """At most one open rollout; generations 1..n without a gap; one rollout and one outbox row per revision."""
    assert rows(database, "SELECT count(*) FROM rollouts WHERE set_id = %s AND state IN ('canary', 'blocked', 'halted')", (set_id,))[0][0] <= 1
    generations = [g for (g,) in rows(database, "SELECT generation FROM revisions WHERE set_id = %s ORDER BY generation", (set_id,))]
    assert generations == list(range(1, len(generations) + 1))
    assert rows(database, "SELECT target_generation FROM rollouts WHERE set_id = %s ORDER BY target_generation", (set_id,)) == [(g,) for g in generations]
    assert rows(database, "SELECT generation FROM outbox WHERE set_id = %s ORDER BY id", (set_id,)) == [(g,) for g in generations]


def rollback_target(database: str, set_id: str) -> int:
    """The oldest generation whose content differs from the newest revision's."""
    [(generation,)] = rows(database, """SELECT min(generation) FROM revisions WHERE set_id = %s AND content_sha256 <>
                                        (SELECT content_sha256 FROM revisions WHERE set_id = %s ORDER BY generation DESC LIMIT 1)""", (set_id, set_id))
    return int(generation)


def draft_version_of(database: str, set_id: str) -> int:
    return int(rows(database, "SELECT version FROM drafts WHERE set_id = %s", (set_id,))[0][0])


def ready_draft(client: TestClient, roles: dict[str, dict[str, str]], database: str, set_id: str, document: dict[str, Any]) -> int:
    version = put_draft(client, roles["editor"], set_id, document, draft_version_of(database, set_id)).json()["version"]
    assert validate(client, roles["editor"], set_id).json()["valid"] is True
    return int(version)


def test_a_rollback_racing_a_publish_leaves_one_winner_and_consistent_history(
    client: TestClient, make_app: Callable[..., FastAPI], roles: dict[str, dict[str, str]],
    token_for: Callable[..., dict[str, str]], database: str,
) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    register_node(database, "edge-c", set_id)
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-c'")  # the publishes open canary rollouts
    wins = {"publish": 0, "rollback": 0}
    for n in range(1, 9):
        fresh = fresh_roles(token_for)
        generation = int(rows(database, "SELECT max(generation) FROM revisions WHERE set_id = %s", (set_id,))[0][0])
        draft = variant(100 + n)
        version = ready_draft(client, fresh, database, set_id, draft)
        target = rollback_target(database, set_id)
        reset = n % 3 == 0
        rollback_body: dict[str, Any] = {"generation": target, **({"reset_draft": True, "draft_version": version} if reset else {})}
        publish_response, rollback_response = race(make_app, [
            ("POST", f"/api/v1/deployment-sets/{set_id}/publish", fresh["publisher"], {"draft_version": version}, f'"{generation}"'),
            ("POST", f"/api/v1/deployment-sets/{set_id}/rollback", fresh["admin"], rollback_body, f'"{generation}"'),
        ])
        statuses = (publish_response.status_code, rollback_response.status_code)
        assert sorted(statuses) in ([201, 412], [201, 503]), (n, statuses)
        loser = rollback_response if publish_response.status_code == 201 else publish_response
        assert loser.json()["code"] in ("generation_conflict", "set_busy"), (n, loser.json())
        assert rows(database, "SELECT max(generation) FROM revisions WHERE set_id = %s", (set_id,)) == [(generation + 1,)]
        assert_set_invariants(database, set_id)
        newest = rows(database, "SELECT kind, rollback_of, content_sha256 FROM revisions WHERE set_id = %s AND generation = %s", (set_id, generation + 1))
        if publish_response.status_code == 201:
            wins["publish"] += 1
            assert newest == [("publish", None, bytes.fromhex(sha_of(draft)))]
            # the refused rollback did not touch the draft
            assert draft_version_of(database, set_id) == version
        else:
            wins["rollback"] += 1
            assert newest == [("rollback", target, bytes.fromhex(rollback_response.json()["content_sha256"]))]
            assert rows(database, "SELECT mode, state, cardinality(cohort) FROM rollouts WHERE set_id = %s AND target_generation = %s",
                        (set_id, generation + 1)) == [("immediate", "promoted", 0)]
            assert draft_version_of(database, set_id) == version + (1 if reset else 0)
    assert sum(wins.values()) == 8


def test_a_draft_reset_racing_a_draft_edit_has_one_winner_and_loses_nothing(
    client: TestClient, make_app: Callable[..., FastAPI], roles: dict[str, dict[str, str]],
    token_for: Callable[..., dict[str, str]], database: str,
) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    for n in range(1, 7):
        fresh = fresh_roles(token_for)
        generation = int(rows(database, "SELECT max(generation) FROM revisions WHERE set_id = %s", (set_id,))[0][0])
        version = draft_version_of(database, set_id)
        target = rollback_target(database, set_id)
        edit = variant(500 + n)
        put_response, rollback_response = race(make_app, [
            ("PUT", f"/api/v1/deployment-sets/{set_id}/draft", fresh["editor"], {"document": edit}, f'"{version}"'),
            ("POST", f"/api/v1/deployment-sets/{set_id}/rollback", fresh["admin"],
             {"generation": target, "reset_draft": True, "draft_version": version}, f'"{generation}"'),
        ])
        [(draft_sha, draft_version, updated_by)] = rows(database, "SELECT sha256(document), version, updated_by FROM drafts WHERE set_id = %s", (set_id,))
        newest = int(rows(database, "SELECT max(generation) FROM revisions WHERE set_id = %s", (set_id,))[0][0])
        assert draft_version == version + 1  # exactly one of the two compare-and-sets moved it
        if put_response.status_code == 200:
            assert (rollback_response.status_code, rollback_response.json()["code"], rollback_response.headers["ETag"]) == (412, "version_conflict", f'"{version + 1}"')
            assert (draft_sha.hex(), updated_by, newest) == (sha_of(edit), "ed", generation)
        else:
            assert (put_response.status_code, rollback_response.status_code) == (412, 201), (n, put_response.text, rollback_response.text)
            assert (draft_sha.hex(), updated_by, newest) == (rollback_response.json()["content_sha256"], "root", generation + 1)
        assert_set_invariants(database, set_id)
