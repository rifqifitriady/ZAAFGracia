"""Token introspection in the control plane: the secret references of an `introspection` policy, the `jwt_profile` and
`introspection` capabilities, and the `ADMIN_AUDIENCE_REUSE` refusal at publish (E2 spec 6.1, 6.3, 9.1, 11.3)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from conftest import create_set, example_document, oidc_settings, publish, publish_document, put_draft, rows, validate
from fastapi.testclient import TestClient
from oidc_issuer import AUDIENCE, FakeIssuer

from gateway_control.audience_guard import CODE, reuse_errors
from gateway_control.distributor import capabilities
from gateway_control.secret_refs import reference_kind, references
from gateway_control.settings import Settings


def introspection(**overrides: Any) -> dict[str, Any]:
    policy: dict[str, Any] = {
        "id": "intro",
        "kind": "introspection",
        "endpoint": "https://idp.example.org/oauth2/introspect",
        "issuer": "https://idp.example.org",
        "audience": "orders",
        "client_auth": {"type": "client_secret_basic", "client_id": "gateway", "client_secret_ref": "idp-secret"},
        "identity": {},
        "allow_any_authenticated": True,
    }
    policy.update(overrides)
    return policy


def jwt(**overrides: Any) -> dict[str, Any]:
    policy: dict[str, Any] = {
        "id": "jwt", "kind": "jwt", "algorithm": "RS256", "issuer": "https://idp.example.org", "audience": "orders",
        "jwks_url": "https://idp.example.org/jwks.json", "refresh_seconds": 300, "max_stale_seconds": 900, "clock_skew_seconds": 5,
    }
    policy.update(overrides)
    return policy


def with_policies(*policies: dict[str, Any], name: str = "intro") -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = name
    document["spec"]["policies"] = list(policies)
    document["spec"]["routes"][0]["policy_ids"] = [policies[0]["id"]]
    return document


# --- references and capabilities ------------------------------------------------------------------


def test_the_client_credential_of_an_introspection_policy_is_a_secret_reference() -> None:
    document = with_policies(introspection(), jwt())
    assert references(document) == [("idp-secret", "/spec/policies/0/client_auth/client_secret_ref")]
    assert reference_kind("/spec/policies/0/client_auth/client_secret_ref") == "client_secret"
    bearer = introspection(client_auth={"type": "bearer", "token_ref": "idp-token"})
    assert references(with_policies(bearer)) == [("idp-token", "/spec/policies/0/client_auth/token_ref")]
    assert reference_kind("/spec/policies/0/client_auth/token_ref") == "client_secret"


@pytest.mark.parametrize("policy", [None, "x", {"kind": "introspection"}, {"kind": "introspection", "client_auth": "x"},
                                    {"kind": "introspection", "client_auth": {"client_secret_ref": 7}}])
def test_a_document_of_an_unexpected_shape_references_nothing(policy: Any) -> None:
    assert references({"spec": {"policies": [policy]}}) == []
    assert references({"spec": {"policies": "x"}}) == []


def test_the_new_capabilities_follow_the_document() -> None:
    assert "jwt_profile" in capabilities.NAMES and "introspection" in capabilities.NAMES
    assert capabilities.NAMES.index("jwt_identity") < capabilities.NAMES.index("jwt_profile")
    assert capabilities.required_capabilities(with_policies(jwt(token_profile="rfc9068"))) == [
        "routing", "managed", "jwt", "jwt_profile"]
    assert capabilities.required_capabilities(with_policies(jwt(required_claims=[{"name": "azp", "one_of": ["a"]}]))) == [
        "routing", "managed", "jwt", "jwt_profile"]
    assert capabilities.required_capabilities(with_policies(jwt())) == ["routing", "managed", "jwt"]
    required = capabilities.required_capabilities(with_policies(introspection()))
    assert required == ["routing", "managed", "secret_bundle", "introspection"]


# --- ADMIN_AUDIENCE_REUSE ----------------------------------------------------------------------------


def test_a_policy_with_the_issuer_and_audience_of_the_control_plane_sign_in_is_reported(issuer: FakeIssuer) -> None:
    oidc = oidc_settings(issuer)
    own = {"issuer": issuer.issuer, "audience": AUDIENCE}
    document = with_policies(
        jwt(**own),
        introspection(**own),
        jwt(id="other"),
        introspection(id="same-issuer", issuer=issuer.issuer),
        jwt(id="same-audience", audience=AUDIENCE),
        introspection(id="same-audience-intro", audience=AUDIENCE),
    )
    assert reuse_errors(document, oidc) == [
        {"code": CODE, "pointer": "/spec/policies/0", "message": reuse_errors(document, oidc)[0]["message"]},
        {"code": CODE, "pointer": "/spec/policies/1", "message": reuse_errors(document, oidc)[1]["message"]},
    ]
    assert "Bearer" not in str(reuse_errors(document, oidc))


@pytest.mark.parametrize("document", [None, "x", {}, {"spec": None}, {"spec": {"policies": "x"}}, {"spec": {"policies": [None, 3, {}]}}])
def test_a_document_of_an_unexpected_shape_has_no_reuse(document: Any, issuer: FakeIssuer) -> None:
    assert reuse_errors(document, oidc_settings(issuer)) == []


def test_other_policy_kinds_are_not_checked(issuer: FakeIssuer) -> None:
    own = {"issuer": issuer.issuer, "audience": AUDIENCE}
    assert reuse_errors({"spec": {"policies": [{"kind": "cors", **own}, {"kind": "authorization", **own}]}}, oidc_settings(issuer)) == []


# --- publish -------------------------------------------------------------------------------------------


@pytest.fixture
def api(make_client: Callable[..., TestClient], make_settings: Callable[..., Settings], secrets_section: dict[str, Any]) -> TestClient:
    return make_client(settings=make_settings(secrets=secrets_section))


@pytest.fixture
def roles(token_for: Callable[..., dict[str, str]]) -> dict[str, dict[str, str]]:
    return {"admin": token_for("root", "gc-admins"), "editor": token_for("ed", "gc-editors"), "publisher": token_for("pub", "gc-publishers")}


def publish_draft(
    api: TestClient, roles: dict[str, dict[str, str]], set_id: str, document: dict[str, Any], *, draft_version: int = 0, generation: int = 0
) -> Any:
    put = put_draft(api, roles["editor"], set_id, document, draft_version)
    assert put.status_code == 200, put.text
    checked = validate(api, roles["editor"], set_id).json()
    assert checked["valid"] is True, checked
    return publish(api, roles["publisher"], set_id, generation, put.json()["version"])


def add_secret(api: TestClient, roles: dict[str, dict[str, str]], set_id: str, secret_id: str = "idp-secret") -> None:
    response = api.post(
        f"/api/v1/deployment-sets/{set_id}/secrets",
        json={"id": secret_id, "kind": "client_secret", "media_type": "application/octet-stream", "value": "a-client-secret-of-32-bytes-here"},
        headers=roles["admin"],
    )
    assert response.status_code == 201, response.text


def test_publish_without_the_client_secret_is_refused_with_the_pointer(api: TestClient, roles: dict[str, dict[str, str]]) -> None:
    set_id = create_set(api, roles["admin"])
    response = publish_draft(api, roles, set_id, with_policies(introspection()))
    assert response.status_code == 422 and response.json()["code"] == "secret_unavailable"
    assert {(e["code"], e["pointer"]) for e in response.json()["errors"]} == {
        ("SECRET_MISSING", "/spec/policies/0/client_auth/client_secret_ref")}


def test_publish_pins_the_client_secret_or_the_bearer_token(api: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(api, roles["admin"])
    add_secret(api, roles, set_id)
    add_secret(api, roles, set_id, "idp-token")
    response = publish_draft(api, roles, set_id, with_policies(introspection()))
    assert response.status_code == 201, response.text
    bearer = introspection(client_auth={"type": "bearer", "token_ref": "idp-token"})
    second = publish_draft(api, roles, set_id, with_policies(bearer, name="bearer"), draft_version=1, generation=1)
    assert second.status_code == 201, second.text
    pins = rows(database, "SELECT generation, secret_id, version FROM revision_secrets WHERE set_id = %s ORDER BY generation", (set_id,))
    assert pins == [(1, "idp-secret", 1), (2, "idp-token", 1)]


def test_a_policy_that_accepts_the_audience_of_the_admin_sign_in_is_not_published(
    api: TestClient, roles: dict[str, dict[str, str]], issuer: FakeIssuer, database: str
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secret(api, roles, set_id)
    own = {"issuer": issuer.issuer, "audience": AUDIENCE}
    document = with_policies(jwt(), introspection(**own), jwt(id="reuse", **own), name="reuse")
    response = publish_draft(api, roles, set_id, document)
    assert response.status_code == 422 and response.json()["code"] == "admin_audience_reuse"
    assert [(e["code"], e["pointer"]) for e in response.json()["errors"]] == [
        ("ADMIN_AUDIENCE_REUSE", "/spec/policies/1"), ("ADMIN_AUDIENCE_REUSE", "/spec/policies/2")]
    assert rows(database, "SELECT count(*) FROM revisions WHERE set_id = %s", (set_id,)) == [(0,)]
    fixed = with_policies(jwt(), introspection(), name="fixed")
    assert publish_draft(api, roles, set_id, fixed, draft_version=1).status_code == 201


def test_a_rollback_to_a_revision_that_reuses_the_admin_audience_is_refused(
    api: TestClient, roles: dict[str, dict[str, str]], issuer: FakeIssuer, database: str
) -> None:
    # A revision that exists from before the guard did (`publish_document` commits what publish commits, without
    # the guard), as one does after an upgrade. A rollback is a republish: it must not bring the policy back.
    set_id = create_set(api, roles["admin"])
    add_secret(api, roles, set_id)
    publish_document(database, set_id, with_policies(introspection(issuer=issuer.issuer, audience=AUDIENCE), name="old"))
    fine = publish_draft(api, roles, set_id, with_policies(introspection(), name="fine"), generation=1)
    assert fine.status_code == 201, fine.text
    refused = api.post(
        f"/api/v1/deployment-sets/{set_id}/rollback", json={"generation": 1}, headers={**roles["admin"], "If-Match": '"2"'}
    )
    assert refused.status_code == 422 and refused.json()["code"] == "admin_audience_reuse", refused.text
    assert [(e["code"], e["pointer"]) for e in refused.json()["errors"]] == [(CODE, "/spec/policies/0")]
    assert rows(database, "SELECT count(*) FROM revisions WHERE set_id = %s", (set_id,)) == [(2,)]
