"""Secret endpoints (E2 spec 9.2): write-only values, admin only, every action audited, nothing echoed."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from conftest import create_set, execute, rows
from fastapi.testclient import TestClient
from pki import TestCa

from gateway_control.settings import Settings

CANARY = "canary-secret-value-do-not-store-in-clear"


@pytest.fixture
def secret_client(make_client: Callable[..., TestClient], make_settings: Callable[..., Settings], secrets_section: dict[str, Any]) -> TestClient:
    return make_client(settings=make_settings(secrets=secrets_section))


@pytest.fixture
def pems(test_ca: TestCa) -> dict[str, str]:
    issued = test_ca.issue("edge-secret-test", ["api.localhost"])
    return {"certificate": issued.cert_file.read_text(), "private_key": issued.key_file.read_text()}


def admin(token_for: Callable[..., dict[str, str]]) -> dict[str, str]:
    return token_for("alice", "gc-admins")


def create(client: TestClient, headers: dict[str, str], set_id: str, **body: Any) -> httpx2.Response:
    payload = {"id": "edge-key", "kind": "tls_private_key", "media_type": "application/x-pem-file", **body}
    return client.post(f"/api/v1/deployment-sets/{set_id}/secrets", json=payload, headers=headers)


def test_a_secret_is_created_without_echoing_its_value(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    response = create(secret_client, headers, set_id, value=pems["private_key"])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["id"] == "edge-key" and body["kind"] == "tls_private_key"
    assert [v["version"] for v in body["versions"]] == [1]
    assert len(body["versions"][0]["sha256_prefix"]) == 8
    assert "BEGIN" not in response.text and "value" not in body
    stored = rows(database, "SELECT ciphertext FROM secret_versions WHERE set_id = %s", (set_id,))
    assert len(stored) == 1 and b"BEGIN" not in bytes(stored[0][0])


def test_listing_shows_metadata_only(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    create(secret_client, headers, set_id, value=pems["private_key"])
    create(secret_client, headers, set_id, id="edge-cert", kind="tls_certificate", value=pems["certificate"])
    listing = secret_client.get(f"/api/v1/deployment-sets/{set_id}/secrets", headers=headers)
    assert listing.status_code == 200
    assert [s["id"] for s in listing.json()["secrets"]] == ["edge-cert", "edge-key"]
    assert "BEGIN" not in listing.text


def test_only_an_admin_may_touch_secrets(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str]
) -> None:
    set_id = create_set(secret_client, admin(token_for))
    for group in ("gc-viewers", "gc-editors", "gc-publishers"):
        headers = token_for("bob", group)
        assert create(secret_client, headers, set_id, value=pems["private_key"]).status_code == 403
        assert secret_client.get(f"/api/v1/deployment-sets/{set_id}/secrets", headers=headers).status_code == 403


def test_a_second_version_retire_and_revoke(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    create(secret_client, headers, set_id, value=pems["private_key"])
    base = f"/api/v1/deployment-sets/{set_id}/secrets/edge-key"
    added = secret_client.post(f"{base}/versions", json={"media_type": "application/x-pem-file", "value": pems["private_key"]}, headers=headers)
    assert added.status_code == 201 and [v["version"] for v in added.json()["versions"]] == [1, 2]
    retired = secret_client.post(f"{base}/versions/1/retire", headers=headers)
    assert retired.status_code == 200 and retired.json()["versions"][0]["retired_at"] is not None
    revoked = secret_client.post(f"{base}/versions/2/revoke", headers=headers)
    assert revoked.json()["versions"][1]["revoked_at"] is not None
    assert secret_client.post(f"{base}/versions/9/revoke", headers=headers).status_code == 404


def test_an_invalid_value_is_refused_without_echo(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    for kind in ("tls_private_key", "tls_certificate", "ca_bundle"):
        response = create(secret_client, headers, set_id, id=f"bad-{kind.replace('_', '-')}", kind=kind, value=CANARY)
        assert response.status_code == 422, (kind, response.text)
        assert CANARY not in response.text
    assert create(secret_client, headers, set_id, id="Bad_Id", value=CANARY).status_code == 422
    assert create(secret_client, headers, set_id, value="").status_code == 422
    big = create(secret_client, headers, set_id, id="too-big", kind="client_secret", value="x" * (1_048_576 + 1))
    assert big.status_code == 422 and CANARY not in big.text
    short = create(secret_client, headers, set_id, id="short-secret", kind="client_secret", value="x" * 15)
    assert short.status_code == 422 and short.json()["code"] == "secret_invalid"


def test_a_client_secret_shows_no_digest_prefix(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    created = create(secret_client, headers, set_id, id="api-client", kind="client_secret", value="y" * 16)
    assert created.status_code == 201, created.text
    assert created.json()["versions"][0]["sha256_prefix"] is None


def test_the_size_limit_counts_bytes_not_characters(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], database: str
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    # 524,289 characters pass the field limit (1,048,576 characters) but are 1,048,578 bytes in UTF-8:
    # refused before anything is sealed.
    wide = create(secret_client, headers, set_id, id="wide", kind="client_secret", value="\u00e9" * 524_289)
    assert wide.status_code == 422 and wide.json()["code"] == "secret_too_large"
    assert rows(database, "SELECT count(*) FROM secrets WHERE set_id = %s", (set_id,)) == [(0,)]
    exact = create(secret_client, headers, set_id, id="exact", kind="client_secret", value="x" * 1_048_576)
    assert exact.status_code == 201, exact.text[:200]
    base = f"/api/v1/deployment-sets/{set_id}/secrets/exact/versions"
    wide_version = secret_client.post(base, json={"media_type": "application/octet-stream", "value": "\u00e9" * 524_289}, headers=headers)
    assert wide_version.status_code == 422 and wide_version.json()["code"] == "secret_too_large"


def test_the_number_of_secrets_and_versions_is_bounded(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    assert create(secret_client, headers, set_id, value=pems["private_key"]).status_code == 201
    # Fill the set and the secret straight in the database; the API check is what is under test.
    execute(
        database,
        "INSERT INTO secrets (set_id, secret_id, kind, created_by) SELECT %s, 'bulk-' || g, 'client_secret', 't' FROM generate_series(1, 255) g",
        (set_id,),
    )
    full = create(secret_client, headers, set_id, id="one-too-many", kind="client_secret", value="x" * 16)
    assert full.status_code == 409 and full.json()["code"] == "secret_limit"
    execute(
        database,
        """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id, created_by)
           SELECT %s, 'edge-key', g, 'application/octet-stream', %s, %s, %s, %s, %s, 'kek-test', 't' FROM generate_series(2, 100) g""",
        (set_id, b"\x01" * 32, b"c" * 17, b"n" * 12, b"w" * 48, b"m" * 12),
    )
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    more = secret_client.post(f"{base}/edge-key/versions", json={"media_type": "application/x-pem-file", "value": pems["private_key"]}, headers=headers)
    assert more.status_code == 409 and more.json()["code"] == "secret_limit"
    listing = secret_client.get(base, headers=headers).json()["secrets"]
    edge = next(s for s in listing if s["id"] == "edge-key")
    assert edge["versions_total"] == 100 and [v["version"] for v in edge["versions"]] == list(range(81, 101))


def test_a_repeated_id_conflicts_and_an_unknown_secret_is_404(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    assert create(secret_client, headers, set_id, value=pems["private_key"]).status_code == 201
    assert create(secret_client, headers, set_id, value=pems["private_key"]).status_code == 409
    missing = secret_client.post(f"/api/v1/deployment-sets/{set_id}/secrets/nope/versions", json={"media_type": "application/octet-stream", "value": "x"}, headers=headers)
    assert missing.status_code == 404


def test_delete_works_until_a_revision_pins_the_secret(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    from conftest import example_document, publish_document

    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    create(secret_client, headers, set_id, value=pems["private_key"])
    create(secret_client, headers, set_id, id="pinned-key", value=pems["private_key"])
    generation = publish_document(database, set_id, example_document())
    execute(
        database,
        """INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256)
           SELECT set_id, %s, secret_id, version, sha256 FROM secret_versions WHERE secret_id = 'pinned-key'""",
        (generation,),
    )
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    assert secret_client.delete(f"{base}/edge-key", headers=headers).status_code == 204
    pinned = secret_client.delete(f"{base}/pinned-key", headers=headers)
    assert pinned.status_code == 409 and pinned.json()["code"] == "secret_in_use"


def test_a_pinned_id_never_leaves_so_a_node_never_sees_it_reused(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    """A node remembers (id, version, digest) and NACKs the same pair with other bytes as SECRET_REUSED.
    That cannot follow from a delete and re-create: whatever a node was sent was pinned by a revision, and a
    pinned secret cannot be deleted. An id that was never pinned may be re-created, and starts at version 1
    again because no node has seen it."""
    from conftest import example_document, publish_document

    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    create(secret_client, headers, set_id, value=pems["private_key"])
    generation = publish_document(database, set_id, example_document())
    execute(
        database,
        """INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256)
           SELECT set_id, %s, secret_id, version, sha256 FROM secret_versions WHERE secret_id = 'edge-key'""",
        (generation,),
    )
    assert secret_client.delete(f"{base}/edge-key", headers=headers).status_code == 409
    assert rows(database, "SELECT count(*) FROM secret_versions WHERE secret_id = 'edge-key'") == [(1,)]
    create(secret_client, headers, set_id, id="never-sent", value=pems["private_key"])
    assert secret_client.delete(f"{base}/never-sent", headers=headers).status_code == 204
    again = create(secret_client, headers, set_id, id="never-sent", value=pems["private_key"])
    assert again.status_code == 201 and [v["version"] for v in again.json()["versions"]] == [1]


def test_every_action_is_audited_with_ids_and_never_the_value(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    create(secret_client, headers, set_id, value=pems["private_key"])
    base = f"/api/v1/deployment-sets/{set_id}/secrets/edge-key"
    secret_client.post(f"{base}/versions", json={"media_type": "application/x-pem-file", "value": pems["private_key"]}, headers=headers)
    secret_client.post(f"{base}/versions/1/retire", headers=headers)
    secret_client.post(f"{base}/versions/2/revoke", headers=headers)
    secret_client.delete(base, headers=token_for("bob", "gc-publishers"))
    actions = [r[0] for r in rows(database, "SELECT action FROM audit_log WHERE action LIKE 'secret.%%' ORDER BY id")]
    assert actions == ["secret.create", "secret.version", "secret.retire", "secret.revoke", "secret.delete"]
    details = rows(database, "SELECT details::text FROM audit_log WHERE action LIKE 'secret.%%'")
    joined = " ".join(r[0] for r in details)
    assert "BEGIN" not in joined and "edge-key" in joined
    denied = rows(database, "SELECT result FROM audit_log WHERE action = 'secret.delete'")
    assert denied == [("denied",)]


def test_without_a_secrets_section_the_endpoints_answer_503(
    client: TestClient, token_for: Callable[..., dict[str, str]]
) -> None:
    headers = admin(token_for)
    set_id = create_set(client, headers)
    response = client.get(f"/api/v1/deployment-sets/{set_id}/secrets", headers=headers)
    assert response.status_code == 503 and response.json()["code"] == "secrets_not_configured"
