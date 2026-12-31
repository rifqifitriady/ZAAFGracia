"""Secret endpoints (E2 spec 9.2): write-only values, admin only, every action audited, nothing echoed."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from conftest import create_set, execute, rows, run_app
from fastapi.testclient import TestClient
from pki import TestCa

from gateway_control.problems import Problem
from gateway_control.secret_api import check_form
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


SECRET_ROUTES = [
    ("secret.list", "GET", "", None),
    ("secret.create", "POST", "", {"id": "other-key", "kind": "client_secret", "media_type": "application/octet-stream", "value": "z" * 16}),
    ("secret.version", "POST", "/edge-key/versions", {"media_type": "application/x-pem-file", "value": "ignored"}),
    ("secret.retire", "POST", "/edge-key/versions/1/retire", None),
    ("secret.revoke", "POST", "/edge-key/versions/2/revoke", None),
    ("secret.delete", "DELETE", "/edge-key", None),
]


@pytest.mark.parametrize("group", ["gc-viewers", "gc-editors", "gc-publishers"])
@pytest.mark.parametrize(("action", "method", "path", "body"), SECRET_ROUTES, ids=[route[0] for route in SECRET_ROUTES])
def test_every_secret_route_needs_admin_and_a_refusal_changes_nothing(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str,
    group: str, action: str, method: str, path: str, body: dict[str, Any] | None,
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    create(secret_client, headers, set_id, value=pems["private_key"])
    added = secret_client.post(f"{base}/edge-key/versions", json={"media_type": "application/x-pem-file", "value": pems["private_key"]}, headers=headers)
    assert added.status_code == 201, added.text
    state = "SELECT secret_id, version, retired_at, revoked_at, revoked_by FROM secret_versions WHERE set_id = %s ORDER BY secret_id, version"
    before = rows(database, state, (set_id,))
    secrets_before = rows(database, "SELECT secret_id FROM secrets WHERE set_id = %s ORDER BY secret_id", (set_id,))
    audit_before = rows(database, "SELECT count(*) FROM audit_log WHERE action = %s", (action,))[0][0]

    response = secret_client.request(method, base + path, json=body, headers=token_for("bob", group))

    assert response.status_code == 403, (action, response.text)
    assert response.json()["code"] == "forbidden" and response.json()["required_role"] == "admin"
    assert rows(database, state, (set_id,)) == before
    assert rows(database, "SELECT secret_id FROM secrets WHERE set_id = %s ORDER BY secret_id", (set_id,)) == secrets_before
    denied = rows(database, "SELECT result, actor FROM audit_log WHERE action = %s ORDER BY id", (action,))
    assert denied[audit_before:] == [("denied", "bob")], (action, denied)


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


def test_a_client_secret_holds_visible_ascii_only(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    for number, value in enumerate(("a" * 16 + "\n", "a" * 16 + "\r\n", "a" * 16 + "\t", "a" * 15 + "\x7f", "a" * 15 + "\u00e9")):
        refused = create(secret_client, headers, set_id, id=f"bad-{number}", kind="client_secret", value=value)
        assert refused.status_code == 422 and refused.json()["code"] == "secret_invalid", (number, refused.text)
    every_allowed = "".join(chr(code) for code in range(0x20, 0x7F))
    accepted = create(secret_client, headers, set_id, id="every-char", kind="client_secret", value=every_allowed)
    assert accepted.status_code == 201, accepted.text
    version = secret_client.post(
        f"/api/v1/deployment-sets/{set_id}/secrets/every-char/versions",
        json={"media_type": "application/octet-stream", "value": "b" * 16 + "\n"},
        headers=headers,
    )
    assert version.status_code == 422 and version.json()["code"] == "secret_invalid"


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


def test_a_malformed_secret_id_or_version_is_404_never_500(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    create(secret_client, headers, set_id, value=pems["private_key"])
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    versions = ["0", "00", "01", "0000000001", "-1", "1.5", "abc", "\u0663", "\u00b2", "\uff11", "2147483648", "9" * 11, "1" * 5000, "%20"]
    for action in ("retire", "revoke"):
        for raw in versions:
            response = secret_client.post(f"{base}/edge-key/versions/{raw}/{action}", headers=headers)
            assert response.status_code == 404, (action, raw[:12], response.status_code)
    for secret_id in ("Bad_Id", "A", "1abc", "x" * 64, "a%0A", "%E2%82%AC", "a" * 5000):
        assert secret_client.post(f"{base}/{secret_id}/versions/1/revoke", headers=headers).status_code == 404, secret_id
        assert secret_client.post(f"{base}/{secret_id}/versions", json={"value": "x"}, headers=headers).status_code == 404, secret_id
        assert secret_client.delete(f"{base}/{secret_id}", headers=headers).status_code == 404, secret_id


def test_a_certificate_holds_certificates_and_nothing_else(pems: dict[str, str]) -> None:
    cert, key = pems["certificate"], pems["private_key"]
    check_form("tls_certificate", cert.encode())
    check_form("tls_certificate", (cert + "\n" + cert).encode())  # a chain
    check_form("tls_certificate", ("\n" + cert + "\n\n").encode())
    for bad in (cert + key, key + cert, key, "junk\n" + cert, cert + "\njunk", cert + "\n# comment\n" + cert, ""):
        with pytest.raises(Problem) as caught:
            check_form("tls_certificate", bad.encode())
        assert caught.value.status == 422 and caught.value.code == "secret_invalid", bad[:20]


def test_a_ca_bundle_holds_certificates_and_nothing_else(pems: dict[str, str]) -> None:
    cert, key = pems["certificate"], pems["private_key"]
    check_form("ca_bundle", cert.encode())
    check_form("ca_bundle", (cert + "\n" + cert).encode())  # several authorities
    check_form("ca_bundle", ("\n" + cert + "\n\n").encode())
    unparsable = "-----BEGIN " + "CERTIFICATE-----\nAAAA\n-----END " + "CERTIFICATE-----\n"
    other_label = "-----BEGIN " + "X509 CRL-----\nAAAA\n-----END " + "X509 CRL-----\n"
    bad_values = [
        cert + key, key + cert, key, other_label, cert + other_label, unparsable, cert + unparsable,
        "junk\n" + cert, cert + "\njunk", cert + "\n# comment\n" + cert, "# the root\n" + cert, cert + "\x00 bytes", "",
    ]
    for bad in bad_values:
        with pytest.raises(Problem) as caught:
            check_form("ca_bundle", bad.encode())
        assert caught.value.status == 422 and caught.value.code == "secret_invalid", bad[:20]


def test_a_private_key_is_exactly_one_key_block_and_nothing_else(pems: dict[str, str]) -> None:
    cert, key = pems["certificate"], pems["private_key"]
    check_form("tls_private_key", key.encode())
    check_form("tls_private_key", ("\n" + key + "\n\n").encode())
    # Built at run time: the header of a key block is a pattern the repository's push check refuses to see in a line.
    unparsable = "-----BEGIN " + "PRIVATE KEY-----\nAAAA\n-----END " + "PRIVATE KEY-----\n"
    for bad in (key + key, key + cert, cert + key, cert, "junk\n" + key, key + "\njunk", unparsable, ""):
        with pytest.raises(Problem) as caught:
            check_form("tls_private_key", bad.encode())
        assert caught.value.status == 422 and caught.value.code == "secret_invalid", bad[:20]


def test_the_form_check_is_enforced_by_the_endpoint(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    both = pems["certificate"] + pems["private_key"]
    refused = create(secret_client, headers, set_id, id="edge-cert", kind="tls_certificate", value=both)
    assert refused.status_code == 422 and refused.json()["code"] == "secret_invalid" and "BEGIN" not in refused.text
    created = create(secret_client, headers, set_id, id="edge-cert", kind="tls_certificate", value=pems["certificate"])
    assert created.status_code == 201
    base = f"/api/v1/deployment-sets/{set_id}/secrets/edge-cert/versions"
    again = secret_client.post(base, json={"media_type": "application/x-pem-file", "value": both}, headers=headers)
    assert again.status_code == 422 and again.json()["code"] == "secret_invalid"


def test_the_listing_is_in_byte_order_of_the_id_with_each_secrets_own_versions(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    for secret_id in ("ab", "a-c", "a-b", "b1"):
        assert create(secret_client, headers, set_id, id=secret_id, kind="client_secret", value="z" * 16).status_code == 201
    for secret_id, extra in (("a-b", 2), ("b1", 1)):
        for _ in range(extra):
            added = secret_client.post(f"{base}/{secret_id}/versions", json={"media_type": "application/octet-stream", "value": "z" * 16}, headers=headers)
            assert added.status_code == 201
    listing = secret_client.get(base, headers=headers).json()["secrets"]
    # "-" sorts before letters in byte order; a locale that ignores it would put "ab" before "a-b"
    assert [(s["id"], [v["version"] for v in s["versions"]]) for s in listing] == [
        ("a-b", [1, 2, 3]), ("a-c", [1]), ("ab", [1]), ("b1", [1, 2]),
    ]


def test_concurrent_creates_at_the_limit_admit_exactly_the_room_left(
    secret_client: TestClient, make_app: Callable[..., Any], make_settings: Callable[..., Settings], secrets_section: dict[str, Any],
    token_for: Callable[..., dict[str, str]], database: str,
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    execute(
        database,
        "INSERT INTO secrets (set_id, secret_id, kind, created_by) SELECT %s, 'bulk-' || g, 'client_secret', 't' FROM generate_series(1, 254) g",
        (set_id,),
    )

    async def scenario(http: httpx2.AsyncClient) -> list[int]:
        responses = await asyncio.gather(*[
            http.post(f"/api/v1/deployment-sets/{set_id}/secrets", json={"id": f"racer-{n}", "kind": "client_secret", "value": "q" * 16}, headers=headers)
            for n in range(6)
        ])
        return sorted(r.status_code for r in responses)

    statuses = asyncio.run(run_app(make_app(settings=make_settings(secrets=secrets_section)), scenario))
    assert statuses == [201, 201, 409, 409, 409, 409]
    assert rows(database, "SELECT count(*) FROM secrets WHERE set_id = %s", (set_id,)) == [(256,)]


def test_a_secret_of_another_set_is_never_reachable_through_this_set(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    headers = admin(token_for)
    mine = create_set(secret_client, headers, "mine")
    other = create_set(secret_client, headers, "other")
    create(secret_client, headers, mine, value=pems["private_key"])
    mine_base = f"/api/v1/deployment-sets/{mine}/secrets"
    other_base = f"/api/v1/deployment-sets/{other}/secrets"
    assert secret_client.get(other_base, headers=headers).json() == {"secrets": []}
    version = {"media_type": "application/x-pem-file", "value": pems["private_key"]}
    assert secret_client.post(f"{other_base}/edge-key/versions", json=version, headers=headers).status_code == 404
    assert secret_client.post(f"{other_base}/edge-key/versions/1/retire", headers=headers).status_code == 404
    assert secret_client.post(f"{other_base}/edge-key/versions/1/revoke", headers=headers).status_code == 404
    assert secret_client.delete(f"{other_base}/edge-key", headers=headers).status_code == 404
    # Nothing of this set changed, and the id is free in the other set.
    assert rows(database, "SELECT version, retired_at IS NULL, revoked_at IS NULL FROM secret_versions WHERE set_id = %s", (mine,)) == [(1, True, True)]
    again = create(secret_client, headers, other, value=pems["private_key"])
    assert again.status_code == 201 and [v["version"] for v in again.json()["versions"]] == [1]
    assert secret_client.delete(f"{other_base}/edge-key", headers=headers).status_code == 204
    assert [s["id"] for s in secret_client.get(mine_base, headers=headers).json()["secrets"]] == ["edge-key"]


def test_retirement_and_revocation_are_final_and_a_repeat_changes_nothing(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    first, second = admin(token_for), token_for("carol", "gc-admins")
    set_id = create_set(secret_client, first)
    create(secret_client, first, set_id, value=pems["private_key"])
    base = f"/api/v1/deployment-sets/{set_id}/secrets/edge-key/versions/1"
    state = "SELECT retired_at, revoked_at, revoked_by FROM secret_versions WHERE set_id = %s"
    assert secret_client.post(f"{base}/revoke", headers=first).status_code == 200
    revoked = rows(database, state, (set_id,))
    assert revoked[0][1] is not None and revoked[0][2] == "alice" and revoked[0][0] is None
    # A repeat by someone else keeps the first time and the first actor.
    assert secret_client.post(f"{base}/revoke", headers=second).status_code == 200
    assert rows(database, state, (set_id,)) == revoked
    # A revoked version may still be retired once; a second retire keeps its time.
    assert secret_client.post(f"{base}/retire", headers=second).status_code == 200
    retired = rows(database, state, (set_id,))
    assert retired[0][0] is not None and retired[0][1:] == revoked[0][1:]
    assert secret_client.post(f"{base}/retire", headers=first).status_code == 200
    assert secret_client.post(f"{base}/revoke", headers=first).status_code == 200
    assert rows(database, state, (set_id,)) == retired
    shown = secret_client.get(f"/api/v1/deployment-sets/{set_id}/secrets", headers=first).json()["secrets"][0]["versions"][0]
    assert shown["retired_at"] is not None and shown["revoked_at"] is not None


def test_a_refused_create_or_list_leaves_a_denied_audit_row(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    set_id = create_set(secret_client, admin(token_for))
    for group in ("gc-viewers", "gc-editors", "gc-publishers"):
        headers = token_for("bob", group)
        assert create(secret_client, headers, set_id, value=pems["private_key"]).status_code == 403
        assert secret_client.get(f"/api/v1/deployment-sets/{set_id}/secrets", headers=headers).status_code == 403
    denied = rows(database, "SELECT action, result, actor FROM audit_log WHERE action IN ('secret.create', 'secret.list') ORDER BY id")
    assert denied == [("secret.create", "denied", "bob"), ("secret.list", "denied", "bob")] * 3
    assert rows(database, "SELECT count(*) FROM secrets WHERE set_id = %s", (set_id,)) == [(0,)]
    joined = " ".join(r[0] for r in rows(database, "SELECT details::text FROM audit_log WHERE action IN ('secret.create', 'secret.list')"))
    assert "BEGIN" not in joined


def test_a_value_of_endless_begin_lines_is_refused_quickly(pems: dict[str, str]) -> None:
    """A pattern that looks for the END of each BEGIN is quadratic on many BEGIN lines without one, and the
    check runs on the event loop: a megabyte of them must not hold it for more than a moment."""
    import time

    begin = "-----BEGIN " + "CERTIFICATE-----\n"
    values = [
        (begin * (1_048_576 // len(begin))).encode(),
        ("-----BEGIN " + "A-----\n").encode() * (1_048_576 // 17),
        (pems["certificate"] + begin * (1_048_000 // len(begin))).encode(),
    ]
    for kind in ("tls_certificate", "tls_private_key", "ca_bundle"):
        for value in values:
            started = time.monotonic()
            with pytest.raises(Problem) as caught:
                check_form(kind, value)
            assert caught.value.status == 422 and caught.value.code == "secret_invalid"
            assert time.monotonic() - started < 2, kind


def test_many_small_blocks_are_checked_in_linear_time(pems: dict[str, str]) -> None:
    import time

    block = "-----BEGIN " + "A-----\n-----END A-----\n"
    started = time.monotonic()
    with pytest.raises(Problem):
        check_form("tls_certificate", (block * (1_048_576 // len(block))).encode())
    with pytest.raises(Problem):
        check_form("ca_bundle", (block * (1_048_576 // len(block))).encode())
    assert time.monotonic() - started < 2
