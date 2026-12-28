"""A revision pins the secret versions it uses (E2 spec 9.3): publish, a secret-only change, rollback."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from conftest import create_set, example_document, publish, put_draft, rows, validate
from fastapi.testclient import TestClient
from pki import TestCa

from gateway_control.secret_digest import open_verified, secrets_sha256
from gateway_control.secret_keys import FileKeyWrap, KeyWrapError, value_aad
from gateway_control.settings import Settings
from gateway_control.store import secrets as secrets_store

VECTOR = Path(__file__).resolve().parents[3] / "contracts/config/test-vectors/secrets-sha256-v1.json"


def test_the_digest_matches_the_shared_vector() -> None:
    for case in json.loads(VECTOR.read_text())["cases"]:
        lines = [
            (s["id"], s["version"], hashlib.sha256(s["value"].encode()).digest()) for s in case["secrets"]
        ]
        assert secrets_sha256(lines).hex() == case["secrets_sha256"], case["name"]
    assert secrets_sha256([]) == b""


def test_an_opened_value_must_match_the_digest_stored_with_it() -> None:
    key_wrap = FileKeyWrap({"kek-a": bytes(range(32))}, "kek-a")
    value = b"a value that is stored"
    aad = value_aad(uuid4(), "edge-key", 1, "client_secret")
    sealed = key_wrap.seal(value, aad=aad)
    assert open_verified(key_wrap, sealed, aad=aad, sha256=hashlib.sha256(value).digest()) == value
    with pytest.raises(KeyWrapError) as caught:
        open_verified(key_wrap, sealed, aad=aad, sha256=hashlib.sha256(b"another value").digest())
    assert "stored value" not in str(caught.value) and value.decode() not in str(caught.value)
    with pytest.raises(KeyWrapError):
        open_verified(key_wrap, sealed, aad=aad + b"x", sha256=hashlib.sha256(value).digest())


def test_a_value_that_fails_its_digest_is_not_left_in_the_traceback() -> None:
    key_wrap = FileKeyWrap({"kek-a": bytes(range(32))}, "kek-a")
    value = b"a plaintext that must not linger"
    aad = value_aad(uuid4(), "edge-key", 1, "client_secret")
    sealed = key_wrap.seal(value, aad=aad)
    with pytest.raises(KeyWrapError) as caught:
        open_verified(key_wrap, sealed, aad=aad, sha256=hashlib.sha256(b"another value").digest())
    error = caught.value
    assert value.decode() not in str(error) and value.decode() not in repr(error.args)
    assert error.__cause__ is None
    frame = error.__traceback__  # starts at this test's own frame, which holds the value it sealed
    checked = 0
    while frame is not None:
        if frame.tb_frame.f_code.co_name != "test_a_value_that_fails_its_digest_is_not_left_in_the_traceback":
            assert all(local != value for local in frame.tb_frame.f_locals.values()), frame.tb_frame.f_code.co_name
            checked += 1
        frame = frame.tb_next
    assert checked >= 1


@pytest.fixture
def api(make_client: Callable[..., TestClient], make_settings: Callable[..., Settings], secrets_section: dict[str, Any]) -> TestClient:
    return make_client(settings=make_settings(secrets=secrets_section))


@pytest.fixture
def roles(token_for: Callable[..., dict[str, str]]) -> dict[str, dict[str, str]]:
    return {
        "admin": token_for("root", "gc-admins"),
        "editor": token_for("ed", "gc-editors"),
        "publisher": token_for("pub", "gc-publishers"),
    }


def refs_document(name: str = "refs") -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = name
    document["spec"]["listeners"][0]["protocol"] = "HTTPS"
    document["spec"]["listeners"][0]["tls"] = {"certificate_ref": "edge-cert", "private_key_ref": "edge-key"}
    return document


def add_secrets(api: TestClient, roles: dict[str, dict[str, str]], set_id: str, ca: TestCa) -> None:
    issued = ca.issue("pins-test", ["api.localhost"])
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    for secret_id, kind, path in (("edge-cert", "tls_certificate", issued.cert_file), ("edge-key", "tls_private_key", issued.key_file)):
        response = api.post(base, json={"id": secret_id, "kind": kind, "media_type": "application/x-pem-file", "value": path.read_text()}, headers=roles["admin"])
        assert response.status_code == 201, response.text


def add_versions(api: TestClient, roles: dict[str, dict[str, str]], set_id: str, ca: TestCa, name: str) -> None:
    issued = ca.issue(name, ["api.localhost"])
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    for secret_id, path in (("edge-cert", issued.cert_file), ("edge-key", issued.key_file)):
        added = api.post(f"{base}/{secret_id}/versions", json={"media_type": "application/x-pem-file", "value": path.read_text()}, headers=roles["admin"])
        assert added.status_code == 201, added.text


def publish_draft(api: TestClient, roles: dict[str, dict[str, str]], set_id: str, document: dict[str, Any], version: int, generation: int) -> Any:
    put = put_draft(api, roles["editor"], set_id, document, version)
    assert put.status_code == 200, put.text
    assert validate(api, roles["editor"], set_id).json()["valid"] is True
    return publish(api, roles["publisher"], set_id, generation, put.json()["version"])


def test_publish_without_the_secrets_is_refused_with_the_pointer(api: TestClient, roles: dict[str, dict[str, str]]) -> None:
    set_id = create_set(api, roles["admin"])
    response = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert response.status_code == 422 and response.json()["code"] == "secret_unavailable"
    errors = response.json()["errors"]
    assert {(e["code"], e["pointer"]) for e in errors} == {
        ("SECRET_MISSING", "/spec/listeners/0/tls/certificate_ref"),
        ("SECRET_MISSING", "/spec/listeners/0/tls/private_key_ref"),
    }


def test_publish_pins_the_latest_usable_versions(api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    response = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert response.status_code == 201, response.text
    pins = rows(database, "SELECT secret_id, version FROM revision_secrets WHERE set_id = %s AND generation = 1 ORDER BY secret_id", (set_id,))
    assert pins == [("edge-cert", 1), ("edge-key", 1)]
    audited = rows(database, "SELECT details FROM audit_log WHERE action = 'secret.pin' ORDER BY id")
    assert [(d[0]["secret_id"], d[0]["secret_version"], d[0]["generation"]) for d in audited] == [("edge-cert", 1, 1), ("edge-key", 1, 1)]


def test_the_highest_version_that_is_not_retired_is_pinned(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    add_versions(api, roles, set_id, test_ca, "pins-test-newer")
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    assert api.post(f"{base}/edge-key/versions/2/retire", headers=roles["admin"]).status_code == 200
    assert publish_draft(api, roles, set_id, refs_document(), 0, 0).status_code == 201
    assert rows(database, "SELECT secret_id, version FROM revision_secrets ORDER BY secret_id") == [("edge-cert", 2), ("edge-key", 1)]


def test_a_revoked_newest_version_falls_back_to_an_older_usable_one(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    add_versions(api, roles, set_id, test_ca, "pins-test-revoked-newest")
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    for secret_id in ("edge-cert", "edge-key"):
        assert api.post(f"{base}/{secret_id}/versions/2/revoke", headers=roles["admin"]).status_code == 200
    assert publish_draft(api, roles, set_id, refs_document(), 0, 0).status_code == 201
    assert rows(database, "SELECT secret_id, version FROM revision_secrets ORDER BY secret_id") == [("edge-cert", 1), ("edge-key", 1)]


def test_a_revoked_newest_version_with_the_older_one_retired_leaves_nothing_to_pin(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    add_versions(api, roles, set_id, test_ca, "pins-test-revoked-retired")
    base = f"/api/v1/deployment-sets/{set_id}/secrets/edge-key/versions"
    assert api.post(f"{base}/2/revoke", headers=roles["admin"]).status_code == 200
    assert api.post(f"{base}/1/retire", headers=roles["admin"]).status_code == 200
    response = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert response.status_code == 422 and response.json()["code"] == "secret_unavailable"
    assert [(e["code"], e["pointer"]) for e in response.json()["errors"]] == [("SECRET_REVOKED", "/spec/listeners/0/tls/private_key_ref")]
    assert rows(database, "SELECT count(*) FROM revision_secrets") == [(0,)]


def test_a_reference_to_a_secret_of_another_kind_is_refused_with_its_pointer(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    swapped = refs_document()
    swapped["spec"]["listeners"][0]["tls"] = {"certificate_ref": "edge-key", "private_key_ref": "edge-cert"}
    response = publish_draft(api, roles, set_id, swapped, 0, 0)
    assert response.status_code == 422 and response.json()["code"] == "secret_kind_mismatch", response.text
    assert {(e["code"], e["pointer"]) for e in response.json()["errors"]} == {
        ("SECRET_KIND_MISMATCH", "/spec/listeners/0/tls/certificate_ref"),
        ("SECRET_KIND_MISMATCH", "/spec/listeners/0/tls/private_key_ref"),
    }
    assert rows(database, "SELECT count(*) FROM revision_secrets") == [(0,)]
    assert rows(database, "SELECT count(*) FROM revisions WHERE set_id = %s", (set_id,)) == [(0,)]


def test_a_certificate_reference_may_not_name_a_bundle_or_a_client_secret(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    authority = test_ca.issue("pins-test-authority", ["api.localhost"]).cert_file.read_text()
    for draft_version, (secret_id, kind, value) in enumerate((("edge-bundle", "ca_bundle", authority), ("edge-client", "client_secret", "c" * 16))):
        created = api.post(base, json={"id": secret_id, "kind": kind, "media_type": "application/octet-stream", "value": value}, headers=roles["admin"])
        assert created.status_code == 201, created.text
        document = refs_document(secret_id)
        document["spec"]["listeners"][0]["tls"]["certificate_ref"] = secret_id
        response = publish_draft(api, roles, set_id, document, draft_version, 0)
        assert response.status_code == 422 and response.json()["code"] == "secret_kind_mismatch", response.text
        assert [(e["code"], e["pointer"]) for e in response.json()["errors"]] == [("SECRET_KIND_MISMATCH", "/spec/listeners/0/tls/certificate_ref")]
        assert kind in response.json()["errors"][0]["message"]


def test_a_document_without_references_pins_nothing(api: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(api, roles["admin"])
    assert publish_draft(api, roles, set_id, example_document(), 0, 0).status_code == 201
    assert rows(database, "SELECT count(*) FROM revision_secrets") == [(0,)]


def test_a_new_secret_version_alone_makes_a_new_generation_with_the_same_content(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    first = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert first.status_code == 201
    again = publish(api, roles["publisher"], set_id, 1, 1)
    assert again.status_code == 409 and again.json()["code"] == "no_changes"
    add_versions(api, roles, set_id, test_ca, "pins-test-2")
    second = publish(api, roles["publisher"], set_id, 1, 1)
    assert second.status_code == 201, second.text
    assert second.json()["generation"] == 2 and second.json()["content_sha256"] == first.json()["content_sha256"]
    pins = rows(database, "SELECT secret_id, version FROM revision_secrets WHERE generation = 2 ORDER BY secret_id")
    assert pins == [("edge-cert", 2), ("edge-key", 2)]
    # The same pins again is no change.
    assert publish(api, roles["publisher"], set_id, 2, 1).status_code == 409


def test_a_revoked_or_retired_only_secret_cannot_be_pinned_and_the_two_are_told_apart(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    assert api.post(f"{base}/edge-key/versions/1/revoke", headers=roles["admin"]).status_code == 200
    assert api.post(f"{base}/edge-cert/versions/1/retire", headers=roles["admin"]).status_code == 200
    response = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert response.status_code == 422 and response.json()["code"] == "secret_unavailable"
    assert {(e["code"], e["pointer"]) for e in response.json()["errors"]} == {
        ("SECRET_MISSING", "/spec/listeners/0/tls/certificate_ref"),  # only a retired version: nothing to publish
        ("SECRET_REVOKED", "/spec/listeners/0/tls/private_key_ref"),  # revoked: the operator must replace it
    }


def test_a_revoke_cannot_slip_in_between_choosing_the_pins_and_committing_them(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The publish transaction is open while `pin_candidates` has run. A second connection doing what the revoke
    endpoint does first (lock the secret row `FOR UPDATE`) must not get the lock until the publish ends."""
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    real = secrets_store.pin_candidates
    seen: dict[str, bool] = {}

    async def spying(conn: Any, the_set: Any, ids: list[str]) -> Any:
        found = await real(conn, the_set, ids)
        with psycopg.connect(database) as other:
            other.execute("SET lock_timeout = '300ms'")
            try:
                other.execute("SELECT 1 FROM secrets WHERE set_id = %s AND secret_id = 'edge-key' FOR UPDATE", (the_set,))
                seen["blocked"] = False
            except psycopg.errors.LockNotAvailable:
                seen["blocked"] = True
        return found

    monkeypatch.setattr(secrets_store, "pin_candidates", spying)
    response = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert response.status_code == 201, response.text
    assert seen == {"blocked": True}
    # Once the publish has committed, the revoke goes through and the next publish refuses it.
    base = f"/api/v1/deployment-sets/{set_id}/secrets/edge-key/versions/1"
    assert api.post(f"{base}/revoke", headers=roles["admin"]).status_code == 200


def test_a_version_revoked_while_a_publish_waits_is_not_pinned(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str
) -> None:
    """The other order: a revoke that already holds the row lock makes the publish wait, and the publish then
    sees the revocation and refuses instead of pinning the version."""
    import threading
    import time

    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    put = put_draft(api, roles["editor"], set_id, refs_document(), 0)
    assert put.status_code == 200 and validate(api, roles["editor"], set_id).json()["valid"] is True
    result: dict[str, Any] = {}

    def run_publish() -> None:
        result["response"] = publish(api, roles["publisher"], set_id, 0, put.json()["version"])

    with psycopg.connect(database) as revoker:
        revoker.execute("SELECT 1 FROM secrets WHERE set_id = %s AND secret_id = 'edge-key' FOR UPDATE", (set_id,))
        thread = threading.Thread(target=run_publish)
        thread.start()
        time.sleep(0.5)  # the publish is now waiting for the row
        assert "response" not in result
        revoker.execute("UPDATE secret_versions SET revoked_at = now(), revoked_by = 'x' WHERE set_id = %s AND secret_id = 'edge-key'", (set_id,))
        revoker.commit()
    thread.join(timeout=20)
    response = result["response"]
    assert response.status_code == 422 and response.json()["code"] == "secret_unavailable"
    assert [(e["code"], e["pointer"]) for e in response.json()["errors"]] == [("SECRET_REVOKED", "/spec/listeners/0/tls/private_key_ref")]
    assert rows(database, "SELECT count(*) FROM revision_secrets") == [(0,)]


def test_pins_beyond_what_one_snapshot_can_carry_are_refused(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    monkeypatch.setattr(secrets_store, "MAX_BUNDLE_SECRETS", 1)
    count = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert count.status_code == 422 and count.json()["code"] == "secrets_too_large"
    monkeypatch.setattr(secrets_store, "MAX_BUNDLE_SECRETS", 64)
    monkeypatch.setattr(secrets_store, "MAX_BUNDLE_BYTES", 100)
    size = publish(api, roles["publisher"], set_id, 0, 1)
    assert size.status_code == 422 and size.json()["code"] == "secrets_too_large"
    monkeypatch.setattr(secrets_store, "MAX_BUNDLE_BYTES", 3_145_728)
    assert publish(api, roles["publisher"], set_id, 0, 1).status_code == 201


def test_rollback_repins_the_old_versions_and_refuses_a_revoked_one(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    assert publish_draft(api, roles, set_id, refs_document("one"), 0, 0).status_code == 201
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    add_versions(api, roles, set_id, test_ca, "pins-test-3")
    assert publish_draft(api, roles, set_id, refs_document("two"), 1, 1).status_code == 201
    rolled = api.post(f"/api/v1/deployment-sets/{set_id}/rollback", json={"generation": 1}, headers={**roles["admin"], "If-Match": '"2"'})
    assert rolled.status_code == 201, rolled.text
    pins = rows(database, "SELECT secret_id, version FROM revision_secrets WHERE generation = 3 ORDER BY secret_id")
    assert pins == [("edge-cert", 1), ("edge-key", 1)]
    # A rollback leaves the same pin audit rows a publish does: two pins in each of the three revisions.
    assert rows(database, "SELECT count(*) FROM audit_log WHERE action = 'secret.pin'") == [(6,)]
    api.post(f"{base}/edge-key/versions/1/revoke", headers=roles["admin"])
    refused = api.post(f"/api/v1/deployment-sets/{set_id}/rollback", json={"generation": 1}, headers={**roles["admin"], "If-Match": '"3"'})
    assert refused.status_code == 422
    # The revoked-pin check runs before the "same content and pins" check, so it is not hidden by it.
    assert refused.json()["code"] == "secret_unavailable"
    assert [(e["code"], e["pointer"]) for e in refused.json()["errors"]] == [("SECRET_REVOKED", "/secrets/edge-key")]
    assert rows(database, "SELECT count(*) FROM revision_secrets") == [(6,)]


def test_a_rollback_holds_the_shared_locks_while_it_checks_for_revocations(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    assert publish_draft(api, roles, set_id, refs_document("one"), 0, 0).status_code == 201
    add_versions(api, roles, set_id, test_ca, "pins-test-4")
    assert publish_draft(api, roles, set_id, refs_document("two"), 1, 1).status_code == 201
    real = secrets_store.revoked_among
    seen: list[bool] = []

    async def spying(conn: Any, the_set: Any, pins: list[Any]) -> Any:
        found = await real(conn, the_set, pins)
        with psycopg.connect(database) as other:
            other.execute("SET lock_timeout = '300ms'")
            try:
                other.execute("SELECT 1 FROM secrets WHERE set_id = %s FOR UPDATE", (the_set,))
                seen.append(False)
            except psycopg.errors.LockNotAvailable:
                seen.append(True)
        return found

    monkeypatch.setattr(secrets_store, "revoked_among", spying)
    rolled = api.post(f"/api/v1/deployment-sets/{set_id}/rollback", json={"generation": 1}, headers={**roles["admin"], "If-Match": '"2"'})
    assert rolled.status_code == 201, rolled.text
    assert seen == [True]


def test_a_pin_must_carry_the_digest_of_the_version_it_names(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    assert publish_draft(api, roles, set_id, example_document(), 0, 0).status_code == 201  # generation 1, no pins
    insert = "INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256) VALUES (%s, 1, 'edge-key', 1, %s)"
    with psycopg.connect(database) as conn:
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            conn.execute(insert, (set_id, b"\x00" * 32))
        conn.rollback()
        (digest,) = rows(database, "SELECT sha256 FROM secret_versions WHERE set_id = %s AND secret_id = 'edge-key'", (set_id,))[0]
        conn.execute(insert, (set_id, bytes(digest)))
        conn.commit()
    assert rows(database, "SELECT count(*) FROM revision_secrets") == [(1,)]


def test_an_index_answers_which_revisions_pin_a_version(database: str) -> None:
    found = rows(database, "SELECT indexdef FROM pg_indexes WHERE tablename = 'revision_secrets' AND indexname = 'revision_secrets_by_version'")
    assert len(found) == 1 and "(set_id, secret_id, version)" in found[0][0]


def test_a_delete_that_races_a_publish_is_a_conflict_not_a_crash(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the pin check misses a pin (it ran before a publish committed), the foreign key refuses the delete and
    the answer is the same 409 `secret_in_use`."""
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    assert publish_draft(api, roles, set_id, refs_document(), 0, 0).status_code == 201

    async def never_pinned(*_: Any) -> bool:
        return False

    monkeypatch.setattr(secrets_store, "is_pinned", never_pinned)
    response = api.delete(f"/api/v1/deployment-sets/{set_id}/secrets/edge-key", headers=roles["admin"])
    assert response.status_code == 409 and response.json()["code"] == "secret_in_use"
    assert rows(database, "SELECT count(*) FROM secret_versions WHERE secret_id = 'edge-key'") == [(1,)]
    assert rows(database, "SELECT result FROM audit_log WHERE action = 'secret.delete'") == [("conflict",)]


def test_a_secret_change_that_does_not_finish_in_time_is_a_retryable_503(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    put = put_draft(api, roles["editor"], set_id, refs_document(), 0)
    assert put.status_code == 200 and validate(api, roles["editor"], set_id).json()["valid"] is True

    async def too_slow(*_: Any) -> None:
        raise psycopg.errors.LockNotAvailable("lock timeout")

    monkeypatch.setattr(secrets_store, "lock_referenced", too_slow)
    response = publish(api, roles["publisher"], set_id, 0, put.json()["version"])
    assert response.status_code == 503 and response.json()["code"] == "secret_busy"
    assert response.headers["Retry-After"] == "1"
    assert rows(database, "SELECT count(*) FROM revisions") == [(0,)]
