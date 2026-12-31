"""End to end: the `rfc9068` token profile and `required_claims` of a `jwt` policy (E2 spec 6.2)."""

from __future__ import annotations

import httpx

from jwks_server import SigningKey
from test_policy import HOST, jwks, jwt_policy, policy_config, signing_key, trust, wait_for  # noqa: F401


def call(gw, token: str | None, path: str = "/api/orders") -> httpx.Response:
    headers = dict(HOST)
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    return httpx.get(f"{gw.url}{path}", headers=headers, timeout=10)


def start(start_gateway, echo, port, jwks, trust, **overrides):  # noqa: F811
    config = policy_config(port, echo().address, [jwt_policy(jwks.url, **overrides)], ["jwt"])
    gw = start_gateway(config, env=trust)
    key = jwks.keys[0]
    # The first JWKS fetch decides when a token can be validated at all.
    wait_for(lambda: call(gw, key.token("probe", header={"typ": "at+jwt"}, client_id="c", jti="j")).status_code != 503)
    return gw


def profile_token(key: SigningKey, *, typ: str = "at+jwt", **claims) -> str:
    claims.setdefault("client_id", "web-app")
    claims.setdefault("jti", "tok-1")
    return key.token("alice", header={"typ": typ}, **claims)


def test_the_rfc9068_profile_needs_the_type_client_id_and_jti(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    gw = start(start_gateway, echo, port, jwks, trust, token_profile="rfc9068")
    assert call(gw, profile_token(signing_key)).status_code == 200
    assert call(gw, profile_token(signing_key, typ="JWT")).status_code == 401, "typ must be at+jwt"
    for missing in ("client_id", "jti"):
        claims = {"client_id": "web-app", "jti": "tok-1"}
        claims[missing] = None  # a null claim is not a present string
        assert call(gw, profile_token(signing_key, **claims)).status_code == 401, missing
    assert call(gw, profile_token(signing_key, client_id="")).status_code == 401
    assert call(gw, profile_token(signing_key, jti=7)).status_code == 401


def test_the_generic_profile_is_the_rule_of_v4(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    gw = start(start_gateway, echo, port, jwks, trust)
    assert call(gw, signing_key.token("alice")).status_code == 200
    assert call(gw, signing_key.token("alice", header={"typ": "at+jwt"})).status_code == 200
    assert call(gw, signing_key.token("alice", header={"typ": "id+jwt"})).status_code == 401


def test_required_claims_must_have_one_of_the_listed_values(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    gw = start(
        start_gateway, echo, port, jwks, trust,
        required_claims=[{"name": "token_use", "one_of": ["access"]}, {"name": "azp", "one_of": ["web-app", "mobile-app"]}],
    )
    assert call(gw, signing_key.token("alice", token_use="access", azp="mobile-app")).status_code == 200
    assert call(gw, signing_key.token("alice", token_use="id", azp="web-app")).status_code == 401, "an ID token"
    assert call(gw, signing_key.token("alice", token_use="access", azp="other")).status_code == 401
    assert call(gw, signing_key.token("alice", azp="web-app")).status_code == 401, "a missing claim does not match"
