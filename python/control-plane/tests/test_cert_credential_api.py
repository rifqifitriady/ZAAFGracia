"""Client certificate key sets, certificate matches and revocations (E2 spec 8.3 and 10.1): one transaction per change, the
grammar the node applies, the audit trail that never holds a full hash."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import create_set, example_document, execute, publish, put_draft, register_node, rows, validate
from fastapi.testclient import TestClient

from gateway_control import api_keys
from gateway_control.settings import Settings

BASE = "/api/v1/deployment-sets"
SPKI = "0f" * 32
CERT_HASH = "c1" * 32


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


def soon(days: float = 30) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


class World:
    """A deployment set with a client certificate key set `partner-certs`, its consumer `orders`, and an API key set."""

    def __init__(self, api: TestClient, roles: dict[str, dict[str, str]]) -> None:
        self.api, self.roles = api, roles
        self.set_id = create_set(api, roles["admin"])
        self.base = f"{BASE}/{self.set_id}/key-sets"
        created = api.post(self.base, json={"id": "partner-certs", "kind": "client_cert"}, headers=roles["admin"])
        assert created.status_code == 201, created.text
        assert api.post(f"{self.base}/partner-certs/consumers", json={"id": "orders", "scopes": ["orders:read"]}, headers=roles["publisher"]).status_code == 201
        assert api.post(self.base, json={"id": "partner-keys"}, headers=roles["admin"]).status_code == 201
        assert api.post(f"{self.base}/partner-keys/consumers", json={"id": "acme"}, headers=roles["publisher"]).status_code == 201

    def cert(self, match_kind: str = "san_dns", match_value: str = "orders.acme.test", **body: Any) -> Any:
        payload = {"consumer": "orders", "match_kind": match_kind, "match_value": match_value, "expires_at": soon(), **body}
        return self.api.post(f"{self.base}/partner-certs/cert-credentials", json=payload, headers=self.roles["publisher"])

    def revocation(self, kind: str = "cert_sha256", value: str = CERT_HASH, **body: Any) -> Any:
        payload = {"kind": kind, "value": value, "until": soon(), **body}
        return self.api.post(f"{self.base}/partner-certs/cert-revocations", json=payload, headers=self.roles["publisher"])

    def generation(self, database: str, key_set: str = "partner-certs") -> int:
        return int(rows(database, "SELECT generation FROM key_sets WHERE id = %s", (key_set,))[0][0])


@pytest.fixture
def world(api: TestClient, roles: dict[str, dict[str, str]]) -> World:
    return World(api, roles)


def test_a_client_cert_key_set_has_no_verifier_key(world: World, database: str) -> None:
    listing = {k["id"]: k for k in world.api.get(world.base, headers=world.roles["viewer"]).json()["key_sets"]}
    assert (listing["partner-certs"]["kind"], listing["partner-certs"]["max_lifetime_days"]) == ("client_cert", 366)
    assert rows(database, "SELECT key_set FROM verifier_keys") == [("partner-keys",)]
    assert rows(database, "SELECT generation FROM key_sets WHERE id = 'partner-certs'") == [(2,)]  # 1 at creation, 2 with the first consumer
    refused = world.api.post(world.base, json={"id": "odd", "kind": "mtls"}, headers=world.roles["admin"])
    assert refused.status_code == 422
    short = world.api.post(world.base, json={"id": "short", "kind": "client_cert", "max_lifetime_days": 30}, headers=world.roles["admin"])
    assert short.status_code == 201 and short.json()["max_lifetime_days"] == 30  # the lifetime bound is kept for both kinds


def test_publisher_registers_a_certificate_and_the_set_generation_rises(world: World, database: str) -> None:
    before = world.generation(database)
    response = world.cert("san_uri", "spiffe://acme/orders", description="orders service")
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert api_keys.lookup_from_text(body["id"]) is not None
    assert (body["consumer"], body["match_kind"], body["match_value"], body["state"], body["description"]) == (
        "orders", "san_uri", "spiffe://acme/orders", "active", "orders service")
    assert "key" not in body and "secret" not in body
    assert world.generation(database) == before + 1
    assert rows(database, "SELECT op, ref FROM credential_changes ORDER BY generation DESC LIMIT 1") == [("upsert_cert_credential", body["id"])]
    listing = world.api.get(f"{world.base}/partner-certs/cert-credentials", headers=world.roles["viewer"])
    assert listing.status_code == 200 and [c["id"] for c in listing.json()["cert_credentials"]] == [body["id"]]
    spki = world.cert("spki_sha256", SPKI)
    assert spki.status_code == 201 and spki.json()["match_value"] == SPKI


def test_viewer_cannot_register(world: World, database: str) -> None:
    before = world.generation(database)
    for role in ("viewer", "editor"):
        denied = world.api.post(
            f"{world.base}/partner-certs/cert-credentials",
            json={"consumer": "orders", "match_kind": "san_dns", "match_value": "a.test", "expires_at": soon()}, headers=world.roles[role],
        )
        assert denied.status_code == 403, role
        assert world.api.post(f"{world.base}/partner-certs/cert-revocations", json={"kind": "cert_sha256", "value": CERT_HASH, "until": soon()}, headers=world.roles[role]).status_code == 403
    cert = world.cert().json()
    assert world.api.post(f"{world.base}/partner-certs/cert-credentials/{cert['id']}/revoke", headers=world.roles["viewer"]).status_code == 403
    assert world.api.get(f"{world.base}/partner-certs/cert-credentials", headers=world.roles["viewer"]).status_code == 200
    assert world.api.get(f"{world.base}/partner-certs/cert-revocations", headers=world.roles["viewer"]).status_code == 200
    assert world.generation(database) == before + 1  # only the registration above changed the set
    assert ("cert_credential.create",) in rows(database, "SELECT action FROM audit_log WHERE result = 'denied'")


@pytest.mark.parametrize(
    ("match_kind", "match_value"),
    [
        ("san_dns", "*.acme.test"), ("san_dns", "Orders.acme.test"), ("san_dns", "orders.acme.test."), ("san_dns", ""), ("san_dns", "a..b"),
        ("san_dns", "-a.test"), ("san_dns", "a b.test"), ("san_dns", "x" * 254),
        ("san_uri", "orders"), ("san_uri", "spiffe:"), ("san_uri", "spiffe://a b"), ("san_uri", "spiffe://a\tb"), ("san_uri", "spiffe://" + "x" * 504),
        ("san_uri", "spiffe://caf\u00e9"),
        ("spki_sha256", "AB" * 32), ("spki_sha256", "ab" * 31), ("spki_sha256", "g" * 64), ("spki_sha256", "ab" * 32 + "\n"),
        ("san_dns", "caf\u00e9.test"), ("mtls", "orders.acme.test"),
    ],
)
def test_a_match_value_outside_the_grammar_is_422(world: World, database: str, match_kind: str, match_value: str) -> None:
    before = world.generation(database)
    response = world.cert(match_kind, match_value)
    assert response.status_code == 422 and response.json()["code"] == "request_invalid", (match_kind, match_value)
    assert world.generation(database) == before and rows(database, "SELECT count(*) FROM cert_credentials") == [(0,)]


def test_a_wildcard_dns_value_is_422(world: World) -> None:
    response = world.cert("san_dns", "*.acme.test")
    assert response.status_code == 422
    assert [e["pointer"] for e in response.json()["errors"]] == ["/match_value"]


def test_an_upper_case_dns_value_is_422(world: World) -> None:
    response = world.cert("san_dns", "Orders.Acme.Test")
    assert response.status_code == 422 and response.json()["errors"][0]["code"] == "match_value_invalid"


def test_a_hash_that_is_not_64_lower_case_hex_is_422(world: World) -> None:
    for value in ("A" * 64, "a" * 63, "a" * 65, "0x" + "a" * 62):
        assert world.cert("spki_sha256", value).status_code == 422, value
        assert world.revocation("spki_sha256", value).status_code == 422, value
        assert world.revocation("cert_sha256", value).status_code == 422, value
    assert world.cert("spki_sha256", "a" * 64).status_code == 201


def test_a_match_value_at_the_limits_is_accepted(world: World) -> None:
    assert world.cert("san_uri", "spiffe://" + "x" * 503).status_code == 201
    assert world.cert("san_dns", ".".join(["a" * 63] * 3 + ["b" * 61])).status_code == 201  # 253 characters
    assert world.cert("san_dns", "a_b.example-1.test").status_code == 201


def test_expiry_is_required_and_bounded(world: World) -> None:
    for expires_at in ((datetime.now(UTC) + timedelta(seconds=10)).isoformat(), soon(400), (datetime.now(UTC) - timedelta(days=1)).isoformat()):
        response = world.cert(expires_at=expires_at)
        assert response.status_code == 422 and response.json()["errors"][0]["code"] == "expires_at_range"
    missing = world.api.post(
        f"{world.base}/partner-certs/cert-credentials", json={"consumer": "orders", "match_kind": "san_dns", "match_value": "a.test"}, headers=world.roles["publisher"]
    )
    assert missing.status_code == 422 and missing.json()["errors"][0]["pointer"] == "/expires_at"
    assert world.cert(expires_at=(datetime.now(UTC) + timedelta(minutes=2)).isoformat()).status_code == 201
    # The bound is the key set's own lifetime, as for keys.
    assert world.api.post(world.base, json={"id": "short-lived", "kind": "client_cert", "max_lifetime_days": 10}, headers=world.roles["admin"]).status_code == 201
    world.api.post(f"{world.base}/short-lived/consumers", json={"id": "orders"}, headers=world.roles["publisher"])
    body = {"consumer": "orders", "match_kind": "san_dns", "match_value": "a.test", "expires_at": soon(20)}
    assert world.api.post(f"{world.base}/short-lived/cert-credentials", json=body, headers=world.roles["publisher"]).status_code == 422
    assert world.api.post(f"{world.base}/short-lived/cert-credentials", json={**body, "expires_at": soon(9)}, headers=world.roles["publisher"]).status_code == 201


def test_the_consumer_must_exist_and_holds_at_most_ten_active_entries(world: World) -> None:
    assert world.cert(consumer="nobody").status_code == 404
    assert world.cert(consumer="Bad_Id").status_code == 422
    for n in range(10):
        assert world.cert("san_dns", f"host{n}.acme.test").status_code == 201
    over = world.cert("san_dns", "host11.acme.test")
    assert over.status_code == 409 and over.json()["code"] == "credential_limit"


def test_the_same_match_for_two_consumers_is_accepted_and_the_node_reports_ambiguous(world: World, database: str) -> None:
    """Ambiguity is a verdict the node reaches per request, so an operator can see it (`auth_reason` `ambiguous`); the
    API does not refuse the registration."""
    assert world.api.post(f"{world.base}/partner-certs/consumers", json={"id": "billing"}, headers=world.roles["publisher"]).status_code == 201
    assert world.cert("san_uri", "spiffe://acme/shared").status_code == 201
    second = world.cert("san_uri", "spiffe://acme/shared", consumer="billing")
    assert second.status_code == 201
    assert rows(database, "SELECT consumer, match_value FROM cert_credentials ORDER BY consumer") == [
        ("billing", "spiffe://acme/shared"), ("orders", "spiffe://acme/shared")]


def test_revoke_is_idempotent_and_keeps_the_slot(world: World, database: str) -> None:
    cert = world.cert().json()
    url = f"{world.base}/partner-certs/cert-credentials/{cert['id']}/revoke"
    revoked = world.api.post(url, headers=world.roles["publisher"])
    assert revoked.status_code == 200 and revoked.json()["state"] == "revoked" and revoked.json()["revoked_at"] is not None
    generation = world.generation(database)
    assert rows(database, "SELECT op, ref FROM credential_changes ORDER BY generation DESC LIMIT 1") == [("cert_revoke", cert["id"])]
    again = world.api.post(url, headers=world.roles["publisher"])
    assert again.status_code == 200 and again.json()["state"] == "revoked"
    assert world.generation(database) == generation  # the second call changed nothing and took no generation
    # The row stays until its expiry: it still counts toward the cap of the set.
    assert rows(database, "SELECT count(*) FROM cert_credentials WHERE revoked_at IS NOT NULL") == [(1,)]
    listing = world.api.get(f"{world.base}/partner-certs/cert-credentials", headers=world.roles["viewer"]).json()["cert_credentials"]
    assert [(c["id"], c["state"]) for c in listing] == [(cert["id"], "revoked")]
    # A revoked entry no longer counts as one of the consumer's ten active ones.
    for n in range(10):
        assert world.cert("san_dns", f"host{n}.acme.test").status_code == 201
    unknown = f"{world.base}/partner-certs/cert-credentials/AAAAAAAAAAAAAAAA/revoke"
    assert world.api.post(unknown, headers=world.roles["publisher"]).status_code == 404
    assert world.api.post(f"{world.base}/partner-certs/cert-credentials/NOTANID/revoke", headers=world.roles["publisher"]).status_code == 404


def test_a_revocation_of_an_unregistered_fingerprint_is_stored(world: World, database: str) -> None:
    before = world.generation(database)
    until = soon(10)
    created = world.revocation("cert_sha256", CERT_HASH, until=until)
    assert created.status_code == 201, created.text
    assert (created.json()["kind"], created.json()["value"]) == ("cert_sha256", CERT_HASH)
    assert rows(database, "SELECT kind, value FROM cert_revocations") == [("cert_sha256", CERT_HASH)]
    assert world.generation(database) == before + 1
    assert rows(database, "SELECT op, ref FROM credential_changes ORDER BY generation DESC LIMIT 1") == [("cert_revoke", f"cert:{CERT_HASH}")]
    key = world.revocation("spki_sha256", SPKI)
    assert key.status_code == 201
    assert rows(database, "SELECT op, ref FROM credential_changes ORDER BY generation DESC LIMIT 1") == [("cert_revoke", f"spki:{SPKI}")]
    listing = world.api.get(f"{world.base}/partner-certs/cert-revocations", headers=world.roles["viewer"]).json()["cert_revocations"]
    assert sorted((r["kind"], r["value"]) for r in listing) == [("cert_sha256", CERT_HASH), ("spki_sha256", SPKI)]
    # The same revocation again is idempotent: nothing changes, no generation is taken.
    generation = world.generation(database)
    again = world.revocation("cert_sha256", CERT_HASH, until=until)
    assert again.status_code == 200 and world.generation(database) == generation


def test_a_revocation_can_be_made_to_last_longer_and_never_shorter(world: World, database: str) -> None:
    first = world.revocation("spki_sha256", SPKI, until=soon(10)).json()
    generation = world.generation(database)
    shorter = world.revocation("spki_sha256", SPKI, until=soon(5))
    assert shorter.status_code == 200 and shorter.json()["until"] == first["until"] and world.generation(database) == generation
    longer = world.revocation("spki_sha256", SPKI, until=soon(20))
    assert longer.status_code == 200 and longer.json()["until"] > first["until"] and world.generation(database) == generation + 1
    assert rows(database, "SELECT count(*) FROM cert_revocations") == [(1,)]


def test_a_revocation_lasts_until_a_time_ahead_within_1830_days(world: World) -> None:
    for until in ((datetime.now(UTC) + timedelta(seconds=10)).isoformat(), (datetime.now(UTC) - timedelta(days=1)).isoformat(), soon(1900)):
        response = world.revocation(until=until)
        assert response.status_code == 422 and response.json()["errors"][0]["pointer"] == "/until"
        assert response.json()["errors"][0]["code"] == "until_range"
    assert world.api.post(
        f"{world.base}/partner-certs/cert-revocations", json={"kind": "cert_sha256", "value": CERT_HASH}, headers=world.roles["publisher"]
    ).status_code == 422
    assert world.revocation(kind="mtls").status_code == 422
    assert world.revocation(until=soon(1829)).status_code == 201


def test_a_revocation_may_outlast_the_key_set_lifetime(world: World) -> None:
    """A certificate's notAfter can be later than the set's max_lifetime_days, and a revocation must not lapse first."""
    assert world.api.post(world.base, json={"id": "short-lived", "kind": "client_cert", "max_lifetime_days": 10}, headers=world.roles["admin"]).status_code == 201
    url = f"{world.base}/short-lived/cert-revocations"
    publisher = world.roles["publisher"]
    for kind, days in (("cert_sha256", 400), ("spki_sha256", 1800)):
        body = {"kind": kind, "value": CERT_HASH, "until": soon(days)}
        assert world.api.post(url, json=body, headers=publisher).status_code == 201, kind
    assert world.api.post(url, json={"kind": "cert_sha256", "value": "ab" * 32, "until": soon(1900)}, headers=publisher).status_code == 422
    # An entry is still bound by the set's own lifetime.
    world.api.post(f"{world.base}/short-lived/consumers", json={"id": "orders"}, headers=publisher)
    entry = {"consumer": "orders", "match_kind": "san_dns", "match_value": "a.test", "expires_at": soon(400)}
    assert world.api.post(f"{world.base}/short-lived/cert-credentials", json=entry, headers=publisher).status_code == 422


def test_the_cap_of_the_set_counts_revocations_and_answers_409(world: World, database: str) -> None:
    execute(
        database,
        """INSERT INTO cert_revocations (set_id, key_set, kind, value, until, created_by)
           SELECT %s, 'partner-certs', 'cert_sha256', lpad(to_hex(g), 64, '0'), now() + interval '10 days', 'test' FROM generate_series(1, 10000) AS g""",
        (world.set_id,),
    )
    full = world.cert()
    assert full.status_code == 409 and full.json()["code"] == "credential_set_full"
    assert world.revocation("spki_sha256", SPKI).status_code == 409


def test_a_set_at_the_size_limit_answers_409(world: World, database: str) -> None:
    execute(
        database,
        """INSERT INTO consumers (set_id, key_set, id, created_by) SELECT %s, 'partner-certs', 'bulk-' || g, 'test' FROM generate_series(1, 400) AS g""",
        (world.set_id,),
    )
    execute(
        database,
        """INSERT INTO cert_credentials (set_id, key_set, id, consumer, match_kind, match_value, created_by, expires_at)
           SELECT %s, 'partner-certs', substring(int8send(g::bigint) FROM 1 FOR 8) || '\\x0000'::bytea, 'bulk-' || (1 + g %% 400),
                  'san_uri', 'spiffe://acme/' || repeat('x', 480) || g, 'test', now() + interval '30 days'
           FROM generate_series(1, 3600) AS g""",
        (world.set_id,),
    )
    before = world.generation(database)
    full = world.cert("san_uri", "spiffe://acme/" + "y" * 480)
    assert full.status_code == 409 and full.json()["code"] == "credential_set_full"
    assert world.generation(database) == before and rows(database, "SELECT count(*) FROM cert_credentials WHERE consumer = 'orders'") == [(0,)]


def test_the_audit_row_carries_no_full_match_value_of_a_hash(world: World, database: str) -> None:
    key = world.cert("spki_sha256", SPKI).json()
    uri = world.cert("san_uri", "spiffe://acme/orders").json()
    world.api.post(f"{world.base}/partner-certs/cert-credentials/{key['id']}/revoke", headers=world.roles["publisher"])
    world.revocation("cert_sha256", CERT_HASH)
    world.revocation("spki_sha256", "ab" * 32)
    trail = rows(database, "SELECT action, details::text FROM audit_log WHERE action LIKE 'cert_%%' ORDER BY id")
    assert [a for a, _ in trail] == ["cert_credential.create", "cert_credential.create", "cert_credential.revoke", "cert_revocation.create", "cert_revocation.create"]
    everything = " ".join(details for _, details in trail)
    for full_hash in (SPKI, CERT_HASH, "ab" * 32):
        assert full_hash not in everything and full_hash[:16] in everything
    assert key["id"] in trail[0][1] and uri["id"] in trail[1][1]
    assert '"match_kind": "spki_sha256"' in trail[0][1] and '"match_kind": "san_uri"' in trail[1][1]
    assert "spiffe://acme/orders" not in everything  # a name is not a secret, but the audit log is read by more people than the mapping
    assert "orders" in trail[0][1]  # the consumer id is named


def test_another_deployment_set_gets_404_before_403(world: World, api: TestClient, roles: dict[str, dict[str, str]]) -> None:
    other = create_set(api, roles["admin"], name="other")
    unknown = "00000000-0000-4000-8000-000000000000"
    for role in ("viewer", "publisher"):
        for set_id in (unknown,):
            url = f"{BASE}/{set_id}/key-sets/partner-certs"
            assert api.post(f"{url}/cert-credentials", json={}, headers=roles[role]).status_code == 404
            assert api.post(f"{url}/cert-revocations", json={}, headers=roles[role]).status_code == 404
            assert api.get(f"{url}/cert-credentials", headers=roles[role]).status_code == 404
    # A key set of another deployment set is no key set of this one.
    body = {"consumer": "orders", "match_kind": "san_dns", "match_value": "a.test", "expires_at": soon()}
    assert api.post(f"{BASE}/{other}/key-sets/partner-certs/cert-credentials", json=body, headers=roles["publisher"]).status_code == 404
    assert api.get(f"{BASE}/{other}/key-sets/partner-certs/cert-revocations", headers=roles["viewer"]).status_code == 404
    assert api.post(f"{BASE}/{other}/key-sets/partner-certs/cert-credentials/AAAAAAAAAAAAAAAA/revoke", headers=roles["publisher"]).status_code == 404
    assert api.post(f"{world.base}/Bad_Key_Set/cert-credentials", json=body, headers=roles["publisher"]).status_code == 404


def test_certificate_endpoints_answer_409_on_an_api_key_set(world: World, database: str) -> None:
    publisher, viewer = world.roles["publisher"], world.roles["viewer"]
    before = world.generation(database, "partner-keys")
    body = {"consumer": "acme", "match_kind": "san_dns", "match_value": "a.test", "expires_at": soon()}
    for response in (
        world.api.post(f"{world.base}/partner-keys/cert-credentials", json=body, headers=publisher),
        world.api.post(f"{world.base}/partner-keys/cert-revocations", json={"kind": "cert_sha256", "value": CERT_HASH, "until": soon()}, headers=publisher),
        world.api.post(f"{world.base}/partner-keys/cert-credentials/AAAAAAAAAAAAAAAA/revoke", headers=publisher),
        world.api.get(f"{world.base}/partner-keys/cert-credentials", headers=viewer),
        world.api.get(f"{world.base}/partner-keys/cert-revocations", headers=viewer),
    ):
        assert (response.status_code, response.json()["code"]) == (409, "key_set_kind_mismatch")
    assert world.generation(database, "partner-keys") == before
    assert rows(database, "SELECT count(*) FROM cert_credentials") == [(0,)] and ("cert_credential.create",) in rows(database, "SELECT action FROM audit_log WHERE result = 'conflict'")


def test_api_key_endpoints_answer_409_on_a_client_cert_set(world: World, database: str) -> None:
    publisher, admin = world.roles["publisher"], world.roles["admin"]
    before = world.generation(database)
    key = f"{world.base}/partner-certs"
    for response in (
        world.api.post(f"{key}/credentials", json={"consumer": "orders", "expires_at": soon()}, headers=publisher),
        world.api.post(f"{key}/credentials/AAAAAAAAAAAAAAAA/rotate", json={}, headers=publisher),
        world.api.post(f"{key}/credentials/AAAAAAAAAAAAAAAA/revoke", headers=publisher),
        world.api.post(f"{key}/verifier-keys/rotate", headers=admin),
        world.api.post(f"{key}/verifier-keys/1/retire", headers=admin),
        world.api.get(f"{key}/credentials", headers=world.roles["viewer"]),
    ):
        assert (response.status_code, response.json()["code"]) == (409, "key_set_kind_mismatch"), response.request.url
    assert world.generation(database) == before
    assert rows(database, "SELECT count(*) FROM verifier_keys WHERE key_set = 'partner-certs'") == [(0,)]


def test_the_api_key_endpoints_answer_409_on_a_client_cert_set_without_a_secrets_section(
    make_client: Callable[..., TestClient], roles: dict[str, dict[str, str]]
) -> None:
    api = make_client()  # no `secrets` section: a certificate set needs none
    set_id = create_set(api, roles["admin"])
    key = f"{BASE}/{set_id}/key-sets/partner-certs"
    assert api.post(f"{BASE}/{set_id}/key-sets", json={"id": "partner-certs", "kind": "client_cert"}, headers=roles["admin"]).status_code == 201
    assert api.post(f"{key}/consumers", json={"id": "orders"}, headers=roles["publisher"]).status_code == 201
    assert api.post(f"{key}/cert-credentials", json={
        "consumer": "orders", "match_kind": "san_dns", "match_value": "a.test", "expires_at": soon()}, headers=roles["publisher"]).status_code == 201
    for response in (
        api.post(f"{key}/credentials", json={"consumer": "orders", "expires_at": soon()}, headers=roles["publisher"]),
        api.post(f"{key}/credentials/AAAAAAAAAAAAAAAA/rotate", json={}, headers=roles["publisher"]),
        api.post(f"{key}/verifier-keys/rotate", headers=roles["admin"]),
    ):
        assert (response.status_code, response.json()["code"]) == (409, "key_set_kind_mismatch"), response.request.url
    # A key set of API keys is still a 503 there.
    assert api.post(f"{BASE}/{set_id}/key-sets", json={"id": "partner-keys"}, headers=roles["admin"]).status_code == 503


def test_a_consumer_with_active_certificates_cannot_be_deleted(world: World) -> None:
    cert = world.cert().json()
    url = f"{world.base}/partner-certs/consumers/orders"
    refused = world.api.delete(url, headers=world.roles["publisher"])
    assert refused.status_code == 409 and refused.json()["code"] == "consumer_has_credentials"
    world.api.post(f"{world.base}/partner-certs/cert-credentials/{cert['id']}/revoke", headers=world.roles["publisher"])
    assert world.api.delete(url, headers=world.roles["publisher"]).status_code == 204


def test_a_client_cert_key_set_in_use_cannot_be_deleted(world: World, database: str) -> None:
    """The set, declared by the newest revision, is kept; so is one that only the baseline of an open canary declares."""
    document = example_document()
    document["metadata"]["name"] = "certs"
    document["spec"]["credential_sets"] = [{"id": "partner-certs", "kind": "client_cert"}]
    put = put_draft(world.api, world.roles["editor"], world.set_id, document, 0)
    assert validate(world.api, world.roles["editor"], world.set_id).json()["valid"] is True
    first = publish(world.api, world.roles["publisher"], world.set_id, 0, put.json()["version"])
    assert first.status_code == 201 and first.json()["rollout"]["state"] == "promoted", first.text
    refused = world.api.delete(f"{world.base}/partner-certs", headers=world.roles["admin"])
    assert (refused.status_code, refused.json()["code"]) == (409, "key_set_in_use")

    register_node(database, "edge-c", world.set_id)
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-c'")
    del document["spec"]["credential_sets"]
    put = put_draft(world.api, world.roles["editor"], world.set_id, document, put.json()["version"])
    assert validate(world.api, world.roles["editor"], world.set_id).json()["valid"] is True
    second = publish(world.api, world.roles["publisher"], world.set_id, 1, put.json()["version"])
    assert second.status_code == 201 and second.json()["rollout"]["state"] == "canary", second.text
    refused = world.api.delete(f"{world.base}/partner-certs", headers=world.roles["admin"])
    assert (refused.status_code, refused.json()["code"]) == (409, "key_set_in_use")
    assert world.api.get(f"{world.base}/partner-certs", headers=world.roles["viewer"]).status_code == 200

    rollout_id = second.json()["rollout"]["id"]
    promoted = world.api.post(f"{BASE}/{world.set_id}/rollouts/{rollout_id}/promote", headers={**world.roles["admin"], "If-Match": '"1"'})
    assert promoted.status_code == 200, promoted.text
    assert world.api.delete(f"{world.base}/partner-certs", headers=world.roles["admin"]).status_code == 204


def test_publish_checks_the_kind_a_declared_key_set_has(world: World) -> None:
    """A declared set of kind client_cert is found now that such a set can exist; one of the other kind is not."""
    document = example_document()
    document["metadata"]["name"] = "certs"
    document["spec"]["credential_sets"] = [{"id": "partner-certs", "kind": "client_cert"}, {"id": "partner-keys", "kind": "client_cert"}]
    put = put_draft(world.api, world.roles["editor"], world.set_id, document, 0)
    assert validate(world.api, world.roles["editor"], world.set_id).json()["valid"] is True
    refused = publish(world.api, world.roles["publisher"], world.set_id, 0, put.json()["version"])
    assert refused.status_code == 422 and refused.json()["code"] == "credential_set_unknown"
    assert [e["pointer"] for e in refused.json()["errors"]] == ["/spec/credential_sets/1"]
    document["spec"]["credential_sets"] = [{"id": "partner-certs", "kind": "client_cert"}]
    put = put_draft(world.api, world.roles["editor"], world.set_id, document, put.json()["version"])
    assert validate(world.api, world.roles["editor"], world.set_id).json()["valid"] is True
    assert publish(world.api, world.roles["publisher"], world.set_id, 0, put.json()["version"]).status_code == 201


def test_credential_status_lists_a_client_cert_set(world: World, database: str) -> None:
    register_node(database, "node-1", world.set_id)
    execute(database, "INSERT INTO node_credential_status (set_id, node_id, key_set, epoch, generation, result) VALUES (%s, 'node-1', 'partner-certs', 1, 1, 'ack')", (world.set_id,))
    status = {s["key_set"]: s for s in world.api.get(f"{BASE}/{world.set_id}/credential-status", headers=world.roles["viewer"]).json()["key_sets"]}
    assert status["partner-certs"]["nodes"][0]["node_id"] == "node-1" and status["partner-certs"]["nodes"][0]["lag"] == 1


def test_a_lapsed_revocation_posted_again_cannot_pass_the_cap(world: World, database: str) -> None:
    execute(
        database,
        """INSERT INTO consumers (set_id, key_set, id, created_by) SELECT %s, 'partner-certs', 'bulk-' || g, 'test' FROM generate_series(1, 1000) AS g""",
        (world.set_id,),
    )
    execute(
        database,
        """INSERT INTO cert_credentials (set_id, key_set, id, consumer, match_kind, match_value, created_by, expires_at)
           SELECT %s, 'partner-certs', substring(int8send(g::bigint) FROM 1 FOR 8) || '\\x0000'::bytea, 'bulk-' || (1 + g %% 1000),
                  'san_dns', 'h' || g || '.acme.test', 'test', now() + interval '30 days'
           FROM generate_series(1, 9999) AS g""",
        (world.set_id,),
    )
    execute(
        database,
        "INSERT INTO cert_revocations (set_id, key_set, kind, value, until, created_by) VALUES (%s, 'partner-certs', 'cert_sha256', %s, now() - interval '1 day', 'test')",
        (world.set_id, CERT_HASH),
    )
    assert world.cert().status_code == 201  # 10,000 live rows now
    before = world.generation(database)
    revived = world.revocation("cert_sha256", CERT_HASH, until=soon(5))
    assert revived.status_code == 409 and revived.json()["code"] == "credential_set_full"
    assert world.generation(database) == before
    assert rows(database, "SELECT count(*) FROM cert_revocations WHERE until > now()") == [(0,)]


def test_a_lapsed_revocation_posted_again_below_the_cap_lives_again(world: World, database: str) -> None:
    execute(
        database,
        "INSERT INTO cert_revocations (set_id, key_set, kind, value, until, created_by) VALUES (%s, 'partner-certs', 'cert_sha256', %s, now() - interval '1 day', 'test')",
        (world.set_id, CERT_HASH),
    )
    before = world.generation(database)
    revived = world.revocation("cert_sha256", CERT_HASH, until=soon(5))
    assert revived.status_code == 200 and world.generation(database) == before + 1
    assert rows(database, "SELECT count(*) FROM cert_revocations WHERE until > now()") == [(1,)]

