"""Key set, consumer and credential endpoints (E2 spec 10.1, 4.4): one transaction per change, a key shown once, nothing secret stored."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import psycopg
import psycopg.sql
import pytest
from conftest import create_set, example_document, publish, put_draft, rows, run_app, validate
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway_control import api_keys
from gateway_control.settings import Settings
from gateway_control.store import sets as sets_store

BASE = "/api/v1/deployment-sets"


@pytest.fixture
def api(make_client: Callable[..., TestClient], make_settings: Callable[..., Settings], secrets_section: dict[str, Any]) -> TestClient:
    return make_client(settings=make_settings(secrets=secrets_section))


@pytest.fixture
def roles(token_for: Callable[..., dict[str, str]]) -> dict[str, dict[str, str]]:
    return {
        "admin": token_for("root", "gc-admins"),
        "publisher": token_for("pub", "gc-publishers"),
        "editor": token_for("ed", "gc-editors"),
        "viewer": token_for("view", "gc-viewers"),
    }


def soon(days: int = 30) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


class World:
    def __init__(self, api: TestClient, roles: dict[str, dict[str, str]]) -> None:
        self.api, self.roles = api, roles
        self.set_id = create_set(api, roles["admin"])
        self.base = f"{BASE}/{self.set_id}/key-sets"
        assert api.post(self.base, json={"id": "partners"}, headers=roles["admin"]).status_code == 201
        assert api.post(f"{self.base}/partners/consumers", json={"id": "acme", "scopes": ["orders:read"]}, headers=roles["publisher"]).status_code == 201

    def key(self, **body: Any) -> Any:
        payload = {"consumer": "acme", "expires_at": soon(), **body}
        return self.api.post(f"{self.base}/partners/credentials", json=payload, headers=self.roles["publisher"])


@pytest.fixture
def world(api: TestClient, roles: dict[str, dict[str, str]]) -> World:
    return World(api, roles)


def test_a_key_set_starts_at_generation_one_with_one_verifier_key(world: World, database: str) -> None:
    listing = world.api.get(world.base, headers=world.roles["viewer"]).json()["key_sets"]
    assert [(k["id"], k["kind"], k["max_lifetime_days"]) for k in listing] == [("partners", "api_key", 366)]
    assert rows(database, "SELECT generation FROM key_sets WHERE id = 'partners'") == [(2,)]  # 1 at creation (with the first key), 2 with the first consumer
    assert rows(database, "SELECT vk_version, retired_at IS NULL FROM verifier_keys") == [(1, True)]
    assert rows(database, "SELECT op, ref FROM credential_changes ORDER BY generation") == [("upsert_consumer", "acme")]


def test_a_key_is_shown_once_and_only_its_verifier_is_stored(world: World, database: str) -> None:
    response = world.key()
    assert response.status_code == 201 and response.headers["cache-control"] == "no-store"
    body = response.json()
    parsed = api_keys.parse(body["key"])
    assert parsed is not None and api_keys.lookup_text(parsed[0]) == body["id"] and body["consumer"] == "acme"
    stored = rows(database, "SELECT lookup_id, mac, vk_version FROM credentials")
    assert len(stored) == 1 and bytes(stored[0][0]) == parsed[0]
    assert parsed[1] not in bytes(stored[0][1]) and body["key"] not in str(rows(database, "SELECT * FROM audit_log"))
    listing = world.api.get(f"{world.base}/partners/credentials", headers=world.roles["viewer"])
    assert body["key"] not in listing.text and listing.json()["credentials"][0]["state"] == "active"


def test_the_mac_is_the_documented_one(world: World, database: str, kek_file: Any) -> None:
    from gateway_control.api_keys import mac
    from gateway_control.secret_keys import FileKeyWrap, Sealed

    body = world.key().json()
    lookup_id, secret = api_keys.parse(body["key"])  # type: ignore[misc]
    set_id = world.set_id
    row = rows(database, "SELECT ciphertext, nonce, wrapped_key, wrap_nonce, kek_id FROM verifier_keys")[0]
    from uuid import UUID

    key = FileKeyWrap({"kek-test": kek_file.read_bytes()}, "kek-test").open(Sealed(bytes(row[0]), bytes(row[1]), bytes(row[2]), bytes(row[3]), row[4]), aad=api_keys.verifier_key_aad(UUID(set_id), "partners", 1))
    assert bytes(rows(database, "SELECT mac FROM credentials")[0][0]) == mac(key, lookup_id, secret)


def test_expiry_is_mandatory_and_bounded(world: World) -> None:
    for expires_at in ((datetime.now(UTC) + timedelta(seconds=10)).isoformat(), soon(400)):
        response = world.key(expires_at=expires_at)
        assert response.status_code == 422 and response.json()["errors"][0]["code"] == "expires_at_range"
    missing = world.api.post(f"{world.base}/partners/credentials", json={"consumer": "acme"}, headers=world.roles["publisher"])
    assert missing.status_code == 422
    assert world.key(expires_at=(datetime.now(UTC) + timedelta(minutes=2)).isoformat()).status_code == 201


def test_rotation_keeps_both_keys_for_the_overlap(world: World, database: str) -> None:
    first = world.key().json()
    rotated = world.api.post(f"{world.base}/partners/credentials/{first['id']}/rotate", json={"overlap_seconds": 3600}, headers=world.roles["publisher"])
    assert rotated.status_code == 201 and rotated.headers["cache-control"] == "no-store"
    second = rotated.json()
    assert second["id"] != first["id"] and second["consumer"] == "acme"
    credentials = {c["id"]: c for c in world.api.get(f"{world.base}/partners/credentials", headers=world.roles["viewer"]).json()["credentials"]}
    old_expiry = datetime.fromisoformat(credentials[first["id"]]["expires_at"].replace("Z", "+00:00"))
    assert datetime.now(UTC) + timedelta(minutes=59) < old_expiry < datetime.now(UTC) + timedelta(minutes=61)
    assert credentials[first["id"]]["replaced_by"] == second["id"] and credentials[second["id"]]["state"] == "active"
    assert rows(database, "SELECT op FROM credential_changes ORDER BY generation DESC, seq LIMIT 2") == [("upsert_credential",), ("upsert_credential",)]


def test_revocation_is_immediate_idempotent_and_final(world: World, database: str) -> None:
    key = world.key().json()
    url = f"{world.base}/partners/credentials/{key['id']}/revoke"
    assert world.api.post(url, headers=world.roles["publisher"]).json()["state"] == "revoked"
    generation = rows(database, "SELECT generation FROM key_sets")[0][0]
    assert world.api.post(url, headers=world.roles["publisher"]).status_code == 200
    assert rows(database, "SELECT generation FROM key_sets")[0][0] == generation  # the second call changed nothing
    assert world.api.post(f"{world.base}/partners/credentials/{key['id']}/rotate", json={}, headers=world.roles["publisher"]).status_code == 409
    assert world.api.post(f"{world.base}/partners/credentials/NOTAKEY/revoke", headers=world.roles["publisher"]).status_code == 404


def test_a_consumer_holds_at_most_ten_active_credentials(world: World) -> None:
    for _ in range(10):
        assert world.key().status_code == 201
    over = world.key()
    assert over.status_code == 409 and over.json()["code"] == "credential_limit"


def test_consumer_updates_need_the_current_version(world: World) -> None:
    url = f"{world.base}/partners/consumers/acme"
    current = world.api.get(url, headers=world.roles["viewer"])
    assert current.headers["etag"] == '"1"'
    body = {"tenant": "default", "scopes": ["orders:read", "orders:write"], "roles": ["partner"], "description": None, "disabled": False}
    assert world.api.put(url, json=body, headers=world.roles["publisher"]).status_code == 428
    updated = world.api.put(url, json=body, headers={**world.roles["publisher"], "If-Match": '"1"'})
    assert updated.status_code == 200 and updated.json()["version"] == 2 and updated.json()["scopes"] == ["orders:read", "orders:write"]
    stale = world.api.put(url, json=body, headers={**world.roles["publisher"], "If-Match": '"1"'})
    assert stale.status_code == 412


def test_consumer_limits_are_enforced(world: World) -> None:
    def make(consumer_id: str, **body: Any) -> Any:
        return world.api.post(f"{world.base}/partners/consumers", json={"id": consumer_id, **body}, headers=world.roles["publisher"])

    assert make("a1", scopes=[f"s{i}" for i in range(9)]).status_code == 422
    assert make("a2", scopes=["has space"]).status_code == 422
    assert make("a3", scopes=["x" * 33]).status_code == 422
    assert make("a4", scopes=["dup", "dup"]).status_code == 422
    assert make("Bad_Id").status_code == 422
    assert make("a5", tenant="9bad").status_code == 422
    assert make("acme").status_code == 409


def test_a_consumer_with_active_credentials_cannot_be_deleted_and_its_id_is_not_reused(world: World) -> None:
    key = world.key().json()
    url = f"{world.base}/partners/consumers/acme"
    assert world.api.delete(url, headers=world.roles["publisher"]).status_code == 409
    world.api.post(f"{world.base}/partners/credentials/{key['id']}/revoke", headers=world.roles["publisher"])
    assert world.api.delete(url, headers=world.roles["publisher"]).status_code == 204
    assert world.api.get(url, headers=world.roles["viewer"]).status_code == 404
    again = world.api.post(f"{world.base}/partners/consumers", json={"id": "acme"}, headers=world.roles["publisher"])
    assert again.status_code == 409 and again.json()["code"] == "consumer_exists"


def full_consumer(consumer: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """The body of a replacement: every mutable field of the consumer as it is now, with the changes applied."""
    current = {k: consumer[k] for k in ("tenant", "scopes", "roles", "description", "disabled")}
    return {**current, **changes}


def test_disabling_a_consumer_is_audited_as_such(world: World, database: str) -> None:
    url = f"{world.base}/partners/consumers/acme"
    current = world.api.get(url, headers=world.roles["viewer"]).json()
    assert world.api.put(url, json=full_consumer(current, disabled=True), headers={**world.roles["publisher"], "If-Match": '"1"'}).status_code == 200
    assert ("consumer.disable",) in rows(database, "SELECT action FROM audit_log")


def test_a_partial_consumer_replacement_is_refused_and_changes_nothing(world: World, database: str) -> None:
    publisher = world.roles["publisher"]
    base = f"{world.base}/partners/consumers"
    assert world.api.post(base, json={"id": "p1", "tenant": "partner-a", "scopes": ["orders:read"], "roles": ["buyer"], "description": "a partner"}, headers=publisher).status_code == 201
    url = f"{base}/p1"
    before = world.api.get(url, headers=world.roles["viewer"]).json()
    generation = rows(database, "SELECT generation FROM key_sets WHERE id = 'partners'")
    complete = full_consumer(before)
    for field in complete:
        partial = {k: v for k, v in complete.items() if k != field}
        refused = world.api.put(url, json=partial, headers={**publisher, "If-Match": '"1"'})
        assert refused.status_code == 422 and refused.json()["code"] == "request_invalid", field
        assert [e["pointer"] for e in refused.json()["errors"]] == [f"/{field}"], field
    only_disabled = world.api.put(url, json={"disabled": True}, headers={**publisher, "If-Match": '"1"'})
    assert only_disabled.status_code == 422
    assert [e["pointer"] for e in only_disabled.json()["errors"]] == ["/tenant", "/scopes", "/roles", "/description"]
    after = world.api.get(url, headers=world.roles["viewer"]).json()
    assert after == before and after["version"] == 1
    assert rows(database, "SELECT generation FROM key_sets WHERE id = 'partners'") == generation


def test_a_full_replacement_that_changes_only_disabled_keeps_the_rest(world: World) -> None:
    publisher = world.roles["publisher"]
    base = f"{world.base}/partners/consumers"
    assert world.api.post(base, json={"id": "p1", "tenant": "partner-a", "scopes": ["orders:read"], "roles": ["buyer"], "description": "a partner"}, headers=publisher).status_code == 201
    url = f"{base}/p1"
    current = world.api.get(url, headers=world.roles["viewer"]).json()
    off = world.api.put(url, json=full_consumer(current, disabled=True), headers={**publisher, "If-Match": '"1"'})
    assert off.status_code == 200 and off.json()["version"] == 2
    assert (off.json()["tenant"], off.json()["scopes"], off.json()["roles"], off.json()["description"], off.json()["disabled"]) == (
        "partner-a", ["orders:read"], ["buyer"], "a partner", True)
    on = world.api.put(url, json=full_consumer(off.json(), disabled=False), headers={**publisher, "If-Match": '"2"'})
    assert on.status_code == 200 and on.json()["version"] == 3
    assert (on.json()["tenant"], on.json()["scopes"], on.json()["roles"], on.json()["description"], on.json()["disabled"]) == (
        "partner-a", ["orders:read"], ["buyer"], "a partner", False)


def test_roles(world: World) -> None:
    viewer, editor, publisher, admin = (world.roles[r] for r in ("viewer", "editor", "publisher", "admin"))
    assert world.api.get(world.base, headers=viewer).status_code == 200
    assert world.api.post(f"{world.base}/partners/credentials", json={"consumer": "acme", "expires_at": soon()}, headers=editor).status_code == 403
    assert world.api.post(f"{world.base}/partners/consumers", json={"id": "x1"}, headers=viewer).status_code == 403
    assert world.api.post(world.base, json={"id": "other"}, headers=publisher).status_code == 403
    assert world.api.post(f"{world.base}/partners/verifier-keys/rotate", headers=publisher).status_code == 403
    assert world.api.post(f"{world.base}/partners/verifier-keys/rotate", headers=admin).status_code == 201


def test_verifier_keys_rotate_and_retire_only_when_unused(world: World) -> None:
    key = world.key().json()
    admin = world.roles["admin"]
    assert world.api.post(f"{world.base}/partners/verifier-keys/rotate", headers=admin).json() == {"vk_version": 2}
    assert world.api.post(f"{world.base}/partners/verifier-keys/1/retire", headers=admin).json()["code"] == "verifier_key_in_use"
    world.api.post(f"{world.base}/partners/credentials/{key['id']}/revoke", headers=world.roles["publisher"])
    assert world.api.post(f"{world.base}/partners/verifier-keys/1/retire", headers=admin).status_code == 200
    assert world.api.post(f"{world.base}/partners/verifier-keys/2/retire", headers=admin).json()["code"] == "verifier_key_last"
    new = world.key().json()  # a new key uses version 2
    assert api_keys.parse(new["key"]) is not None


def test_a_compromised_verifier_key_is_retired_with_its_credentials_in_one_change(world: World, database: str) -> None:
    admin = world.roles["admin"]
    first, second = world.key().json(), world.key().json()
    assert world.api.post(f"{world.base}/partners/verifier-keys/rotate", headers=admin).json() == {"vk_version": 2}
    survivor = world.key().json()  # verifies under version 2
    generation = rows(database, "SELECT generation FROM key_sets WHERE id = 'partners'")[0][0]
    refused = world.api.post(f"{world.base}/partners/verifier-keys/1/retire", headers=admin)
    assert refused.status_code == 409 and refused.json()["code"] == "verifier_key_in_use"
    assert rows(database, "SELECT generation FROM key_sets WHERE id = 'partners'")[0][0] == generation, "a refusal changes nothing"

    forced = world.api.post(f"{world.base}/partners/verifier-keys/1/retire?force=true", headers=admin)
    assert forced.status_code == 200 and forced.json() == {"vk_version": 1, "retired": True}
    assert rows(database, "SELECT generation FROM key_sets WHERE id = 'partners'")[0][0] == generation + 1, "one change for all of it"
    changes = rows(database, "SELECT op FROM credential_changes WHERE key_set = 'partners' AND generation = %s ORDER BY seq", (generation + 1,))
    assert changes == [("revoke",), ("revoke",), ("vk_retire",)]
    states = {c["id"]: c["state"] for c in world.api.get(f"{world.base}/partners/credentials", headers=world.roles["viewer"]).json()["credentials"]}
    assert states[first["id"]] == states[second["id"]] == "revoked" and states[survivor["id"]] == "active"
    assert rows(database, "SELECT vk_version, retired_at IS NULL FROM verifier_keys ORDER BY vk_version") == [(1, False), (2, True)]
    trail = rows(database, "SELECT details->>'revoked_credentials' FROM audit_log WHERE action = 'verifier_key.rotate' ORDER BY id DESC LIMIT 1")
    assert trail == [("2",)]
    # The last live version is never retired, forced or not.
    assert world.api.post(f"{world.base}/partners/verifier-keys/2/retire?force=true", headers=admin).json()["code"] == "verifier_key_last"


def test_the_audit_trail_names_ids_never_keys(world: World, database: str) -> None:
    key = world.key().json()
    world.api.post(f"{world.base}/partners/credentials/{key['id']}/revoke", headers=world.roles["publisher"])
    trail = rows(database, "SELECT action, details::text FROM audit_log WHERE action IN ('credential.create', 'credential.revoke') ORDER BY id")
    assert [a for a, _ in trail] == ["credential.create", "credential.revoke"]
    assert all(key["key"] not in details and key["key"].split("_", 1)[1][16:] not in details for _, details in trail)
    assert all(key["id"] in details for _, details in trail)


def spellings(raw: bytes) -> list[str]:
    """Every text a binary secret could be written down as: hex, base32, base64 and base64url, with and without padding."""
    standard, url = base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode()
    return list(dict.fromkeys([raw.hex(), api_keys.b32encode(raw), standard, standard.rstrip("="), url, url.rstrip("=")]))  # base64 and base64url often agree


def test_no_secret_material_reaches_a_response_the_audit_trail_or_the_logs(
    world: World, database: str, kek_file: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """The verifier key, the key's secret half and its stored mac are canaries: they may be shown nowhere but the one create
    response that carries the key, including on the paths of an expired key, a retired verifier key and a forced retirement."""
    from uuid import UUID

    from conftest import execute

    from gateway_control.secret_keys import FileKeyWrap, Sealed

    publisher, admin, viewer = world.roles["publisher"], world.roles["admin"], world.roles["viewer"]
    capsys.readouterr()
    created = world.key()
    assert created.status_code == 201
    shown = created.json()["key"]
    lookup_id, secret = api_keys.parse(shown)  # type: ignore[misc]
    row = rows(database, "SELECT ciphertext, nonce, wrapped_key, wrap_nonce, kek_id FROM verifier_keys WHERE vk_version = 1")[0]
    verifier = FileKeyWrap({"kek-test": kek_file.read_bytes()}, "kek-test").open(
        Sealed(bytes(row[0]), bytes(row[1]), bytes(row[2]), bytes(row[3]), row[4]), aad=api_keys.verifier_key_aad(UUID(world.set_id), "partners", 1)
    )
    stored_mac = bytes(rows(database, "SELECT mac FROM credentials")[0][0])
    canaries = [shown, *spellings(secret), *spellings(verifier), *spellings(stored_mac)]
    assert all(canaries)

    # An expired key: its expiry is shortened into the past, as the append-only rule allows.
    execute(database, "UPDATE credentials SET expires_at = now() - interval '1 minute' WHERE lookup_id = %s", (lookup_id,))
    responses = [
        world.api.get(f"{world.base}/partners/credentials", headers=viewer),
        world.api.post(f"{world.base}/partners/credentials/{created.json()['id']}/rotate", json={}, headers=publisher),
        world.api.post(f"{world.base}/partners/credentials/{created.json()['id']}/revoke", headers=publisher),
    ]
    assert [r.status_code for r in responses] == [200, 409, 200]
    assert responses[0].json()["credentials"][0]["state"] == "expired"

    # A second verifier key, a key under it, and a forced retirement of the first one.
    assert world.api.post(f"{world.base}/partners/verifier-keys/rotate", headers=admin).status_code == 201
    second = world.key()
    assert second.status_code == 201
    second_lookup, second_secret = api_keys.parse(second.json()["key"])  # type: ignore[misc]
    canaries += [second.json()["key"], *spellings(second_secret), *spellings(bytes(rows(database, "SELECT mac FROM credentials WHERE lookup_id = %s", (second_lookup,))[0][0]))]
    responses += [
        world.api.post(f"{world.base}/partners/verifier-keys/1/retire?force=true", headers=admin),
        world.api.post(f"{world.base}/partners/verifier-keys/1/retire", headers=admin),
        world.api.get(world.base, headers=viewer),
        world.api.get(f"{world.base}/partners", headers=viewer),
        world.api.get(f"{world.base}/partners/consumers", headers=viewer),
        world.api.get(f"{world.base}/partners/consumers/acme", headers=viewer),
        world.api.get(f"{world.base}/partners/credentials", headers=viewer),
        world.api.get(f"{BASE}/{world.set_id}/credential-status", headers=viewer),
        world.api.post(f"{world.base}/partners/credentials/{shown}/revoke", headers=publisher),  # a key pasted into the path
    ]
    for response in responses:
        assert response.status_code < 500, response.text

    trail = json.dumps(rows(database, "SELECT * FROM audit_log"), default=str)
    log = capsys.readouterr()
    for canary in canaries:
        for place, text in [("response", [r.text for r in responses]), ("audit", [trail]), ("log", [log.err, log.out])]:
            assert all(canary not in item for item in text), (place, canary[:6])
    # Only the two create responses carry a key, and each its own.
    assert second.json()["key"] in second.text and shown in created.text
    assert all(spelling not in created.text for spelling in spellings(verifier) + spellings(stored_mac))


def test_a_deleted_key_set_keeps_its_id(world: World) -> None:
    assert world.api.delete(f"{world.base}/partners", headers=world.roles["admin"]).status_code == 204
    assert world.api.get(f"{world.base}/partners", headers=world.roles["viewer"]).status_code == 404
    assert world.api.post(world.base, json={"id": "partners"}, headers=world.roles["admin"]).json()["code"] == "key_set_exists"


def test_publish_checks_that_declared_key_sets_exist(world: World) -> None:
    document = example_document()
    document["metadata"]["name"] = "keys"
    document["spec"]["credential_sets"] = [{"id": "missing", "kind": "api_key"}]
    put = put_draft(world.api, world.roles["editor"], world.set_id, document, 0)
    assert put.status_code == 200
    assert validate(world.api, world.roles["editor"], world.set_id).json()["valid"] is True
    refused = publish(world.api, world.roles["publisher"], world.set_id, 0, put.json()["version"])
    assert refused.status_code == 422 and refused.json()["code"] == "credential_set_unknown"
    assert refused.json()["errors"] == [{"code": "UNKNOWN_REFERENCE", "pointer": "/spec/credential_sets/0", "message": "no key set with this id and kind exists in this deployment set"}]
    document["spec"]["credential_sets"] = [{"id": "partners", "kind": "api_key"}]
    put = put_draft(world.api, world.roles["editor"], world.set_id, document, put.json()["version"])
    assert validate(world.api, world.roles["editor"], world.set_id).json()["valid"] is True
    assert publish(world.api, world.roles["publisher"], world.set_id, 0, put.json()["version"]).status_code == 201
    assert world.api.delete(f"{world.base}/partners", headers=world.roles["admin"]).json()["code"] == "key_set_in_use"


def test_a_key_set_the_baseline_of_an_open_rollout_declares_cannot_be_deleted(world: World, database: str) -> None:
    """Nodes outside a canary cohort still run the baseline: deleting a key set it declares would stop the set's
    beacons and revocations on them, and their routes would answer 503 once the set went stale."""
    from conftest import execute, register_node

    document = example_document()
    document["metadata"]["name"] = "keys"
    document["spec"]["credential_sets"] = [{"id": "partners", "kind": "api_key"}]
    put = put_draft(world.api, world.roles["editor"], world.set_id, document, 0)
    assert validate(world.api, world.roles["editor"], world.set_id).json()["valid"] is True
    first = publish(world.api, world.roles["publisher"], world.set_id, 0, put.json()["version"])
    assert first.status_code == 201 and first.json()["rollout"]["state"] == "promoted", first.text

    register_node(database, "edge-c", world.set_id)
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-c'")
    del document["spec"]["credential_sets"]
    put = put_draft(world.api, world.roles["editor"], world.set_id, document, put.json()["version"])
    assert validate(world.api, world.roles["editor"], world.set_id).json()["valid"] is True
    second = publish(world.api, world.roles["publisher"], world.set_id, 1, put.json()["version"])
    assert second.status_code == 201 and second.json()["rollout"]["state"] == "canary", second.text
    assert rows(database, "SELECT target_generation, baseline_generation, state FROM rollouts ORDER BY 1") == [(1, None, "promoted"), (2, 1, "canary")]

    refused = world.api.delete(f"{world.base}/partners", headers=world.roles["admin"])
    assert (refused.status_code, refused.json()["code"]) == (409, "key_set_in_use")
    assert world.api.get(f"{world.base}/partners", headers=world.roles["viewer"]).status_code == 200

    rollout_id = second.json()["rollout"]["id"]
    promoted = world.api.post(f"{BASE}/{world.set_id}/rollouts/{rollout_id}/promote", headers={**world.roles["admin"], "If-Match": '"1"'})
    assert promoted.status_code == 200, promoted.text
    assert world.api.delete(f"{world.base}/partners", headers=world.roles["admin"]).status_code == 204


def test_credential_status_lists_each_node(world: World, database: str) -> None:
    from conftest import register_node

    register_node(database, "node-1", world.set_id)
    from conftest import execute

    execute(database, "INSERT INTO node_credential_status (set_id, node_id, key_set, epoch, generation, result) VALUES (%s, 'node-1', 'partners', 1, 1, 'ack')", (world.set_id,))
    status = world.api.get(f"{BASE}/{world.set_id}/credential-status", headers=world.roles["viewer"]).json()["key_sets"]
    assert status[0]["key_set"] == "partners" and status[0]["generation"] == 2
    assert status[0]["nodes"][0]["node_id"] == "node-1" and status[0]["nodes"][0]["lag"] == 1


def test_a_key_pasted_into_a_path_is_refused_and_never_written_down(world: World, database: str) -> None:
    key = world.key().json()["key"]
    publisher = world.roles["publisher"]
    assert world.api.post(f"{world.base}/partners/credentials/{key}/revoke", headers=publisher).status_code == 404
    assert world.api.post(f"{world.base}/partners/credentials/{key}/rotate", json={}, headers=publisher).status_code == 404
    body = {"tenant": "default", "scopes": [], "roles": [], "description": None, "disabled": False}
    assert world.api.put(f"{world.base}/partners/consumers/{key}", json=body, headers={**publisher, "If-Match": '"1"'}).status_code == 404
    assert world.api.delete(f"{world.base}/{key}/consumers/acme", headers=publisher).status_code == 404
    assert key not in str(rows(database, "SELECT * FROM audit_log")) and key.split("_", 1)[1][16:] not in str(rows(database, "SELECT * FROM audit_log"))


def test_text_fields_refuse_control_characters(world: World) -> None:
    publisher = world.roles["publisher"]
    assert world.api.post(f"{world.base}/partners/consumers", json={"id": "x1", "description": "a\u0000b"}, headers=publisher).status_code == 422
    assert world.key(description="a\u0000b").status_code == 422
    assert world.key(description="ci pipeline").status_code == 201


def test_a_consumer_created_disabled_starts_at_version_one(world: World) -> None:
    created = world.api.post(f"{world.base}/partners/consumers", json={"id": "off", "disabled": True}, headers=world.roles["publisher"])
    assert created.status_code == 201 and created.json()["version"] == 1 and created.json()["disabled"] is True and created.headers["etag"] == '"1"'


def test_rotation_with_no_overlap_ends_the_old_key_now(world: World) -> None:
    first = world.key().json()
    rotated = world.api.post(f"{world.base}/partners/credentials/{first['id']}/rotate", json={"overlap_seconds": 0}, headers=world.roles["publisher"])
    assert rotated.status_code == 201
    states = {c["id"]: c["state"] for c in world.api.get(f"{world.base}/partners/credentials", headers=world.roles["viewer"]).json()["credentials"]}
    assert states[first["id"]] == "expired" and states[rotated.json()["id"]] == "active"
    assert world.api.post(f"{world.base}/partners/credentials/{first['id']}/rotate", json={}, headers=world.roles["publisher"]).status_code == 409


def test_rotation_bounds_are_checked(world: World) -> None:
    first = world.key().json()
    url = f"{world.base}/partners/credentials/{first['id']}/rotate"
    publisher = world.roles["publisher"]
    assert world.api.post(url, json={"overlap_seconds": 2_592_001}, headers=publisher).status_code == 422
    assert world.api.post(url, json={"expires_at": soon(400)}, headers=publisher).json()["errors"][0]["code"] == "expires_at_range"


def test_verifier_key_versions_are_parsed_strictly(world: World) -> None:
    admin = world.roles["admin"]
    for version in ("0", "01", "x", "99", "1" * 20):
        assert world.api.post(f"{world.base}/partners/verifier-keys/{version}/retire", headers=admin).status_code == 404


def test_every_change_takes_one_generation_and_one_outbox_row(world: World, database: str) -> None:
    key = world.key().json()
    world.api.post(f"{world.base}/partners/credentials/{key['id']}/revoke", headers=world.roles["publisher"])
    world.api.post(f"{world.base}/partners/verifier-keys/rotate", headers=world.roles["admin"])
    generation = rows(database, "SELECT generation FROM key_sets")[0][0]
    assert rows(database, "SELECT generation FROM credential_outbox ORDER BY generation") == [(g,) for g in range(2, generation + 1)]
    assert rows(database, "SELECT DISTINCT generation FROM credential_changes ORDER BY generation") == [(g,) for g in range(2, generation + 1)]


def hold_the_set_lock(dsn: str, set_id: str, seconds: float) -> threading.Thread:
    """Another transaction holding the set row as a publish does, for `seconds`; returns once it holds it."""
    locked = threading.Event()

    def hold() -> None:
        with psycopg.connect(dsn) as conn:
            conn.execute("SELECT id FROM deployment_sets WHERE id = %s FOR NO KEY UPDATE", (set_id,))
            locked.set()
            time.sleep(seconds)

    holder = threading.Thread(target=hold)
    holder.start()
    assert locked.wait(10)
    return holder


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_creating_and_deleting_key_sets_wait_for_the_set_lock_and_give_set_busy(world: World, database: str, method: str) -> None:
    holder = hold_the_set_lock(database, world.set_id, 7)
    started = time.monotonic()
    try:
        if method == "POST":
            busy = world.api.post(world.base, json={"id": "other"}, headers=world.roles["admin"])
        else:
            busy = world.api.delete(f"{world.base}/partners", headers=world.roles["admin"])
        waited = time.monotonic() - started
    finally:
        holder.join()
    assert 4.5 <= waited < 7
    assert (busy.status_code, busy.json()["code"], busy.headers["Retry-After"]) == (503, "set_busy", "1")
    assert rows(database, "SELECT id FROM key_sets WHERE deleted_at IS NULL ORDER BY id") == [("partners",)]


@pytest.mark.parametrize("isolation", ["repeatable read", "serializable"])
def test_key_set_changes_take_the_set_lock_under_read_committed(
    make_client: Callable[..., TestClient], make_settings: Callable[..., Settings], secrets_section: dict[str, Any],
    roles: dict[str, dict[str, str]], database: str, monkeypatch: pytest.MonkeyPatch, isolation: str,
) -> None:
    """With a stricter server default, a snapshot taken before the lock was granted would hide a publish that
    committed meanwhile: the isolation level is set before the lock is asked for."""
    with psycopg.connect(database, autocommit=True) as conn:
        name = conn.execute("SELECT current_database()").fetchone()
        assert name is not None
        conn.execute(psycopg.sql.SQL("ALTER DATABASE {} SET default_transaction_isolation = {}").format(
            psycopg.sql.Identifier(name[0]), psycopg.sql.Literal(isolation)))
    world = World(make_client(settings=make_settings(secrets=secrets_section)), roles)
    seen: list[str] = []
    original = sets_store.lock

    async def spy(conn: Any, set_id: Any) -> None:
        seen.append(str((await (await conn.execute("SHOW transaction_isolation")).fetchone())["transaction_isolation"]))
        await original(conn, set_id)

    monkeypatch.setattr(sets_store, "lock", spy)
    assert world.api.post(world.base, json={"id": "other"}, headers=roles["admin"]).status_code == 201
    assert world.api.delete(f"{world.base}/other", headers=roles["admin"]).status_code == 204
    assert seen == ["read committed", "read committed"]


def test_racing_key_set_creates_cannot_pass_the_limit(
    world: World, make_app: Callable[..., FastAPI], make_settings: Callable[..., Settings], secrets_section: dict[str, Any], database: str
) -> None:
    for n in range(14):
        assert world.api.post(world.base, json={"id": f"ks-{n}"}, headers=world.roles["admin"]).status_code == 201
    assert rows(database, "SELECT count(*) FROM key_sets WHERE deleted_at IS NULL") == [(15,)]
    # Both creates start while another transaction holds the set row, so they meet at the lock whatever the timing.
    holder = hold_the_set_lock(database, world.set_id, 1.5)

    async def scenario(http: httpx2.AsyncClient) -> list[httpx2.Response]:
        return list(await asyncio.gather(*(http.post(world.base, json={"id": name}, headers=world.roles["admin"]) for name in ("one", "two"))))

    try:
        responses = asyncio.run(run_app(make_app(settings=make_settings(secrets=secrets_section)), scenario))
    finally:
        holder.join()
    assert sorted(r.status_code for r in responses) == [201, 409]
    assert [r.json()["code"] for r in responses if r.status_code == 409] == ["key_set_limit"]
    assert rows(database, "SELECT count(*) FROM key_sets WHERE deleted_at IS NULL") == [(16,)]
