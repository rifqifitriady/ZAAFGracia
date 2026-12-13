"""End-to-end JWT and local rate-limit policies (V4, spec section 3)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import httpx
import pytest

from conftest import backend, make_config
from jwks_server import AUDIENCE, ISSUER, JwksServer, SigningKey

HOST = {"host": "api.localhost"}


def wait_for(predicate, timeout: float = 20.0, interval: float = 0.1):
    """Polls until `predicate()` returns a truthy value; returns it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


def jwt_policy(url: str, **overrides) -> dict:
    return {"id": "jwt", "kind": "jwt", "algorithm": "RS256", "issuer": ISSUER, "audience": AUDIENCE,
            "jwks_url": url, "refresh_seconds": 300, "max_stale_seconds": 900,
            "clock_skew_seconds": 5, **overrides}


def limit_policy(policy_id: str, key: str, rate: int, burst: int) -> dict:
    return {"id": policy_id, "kind": "local_rate_limit", "rate_per_second": rate, "burst": burst, "key": key}


def policy_config(port: int, upstream: str, policies: list[dict], bound: list[str]) -> dict:
    config = make_config(port, [backend("echo", upstream)])
    config["spec"]["policies"] = policies
    config["spec"]["routes"][0]["policy_ids"] = bound
    return config


@pytest.fixture
def signing_key() -> SigningKey:
    return SigningKey("k1")


@pytest.fixture
def jwks(ca, signing_key):
    issued = ca.issue("jwks", ["localhost"])
    server = JwksServer(issued.cert_file, issued.key_file, [signing_key])
    yield server
    server.stop()


@pytest.fixture
def trust(ca) -> dict[str, str]:
    """Makes gatewayd's system trust store the test CA (OpenSSL honours
    SSL_CERT_FILE), so the JWKS fetch is verified, not skipped."""
    return {"SSL_CERT_FILE": str(ca.ca_file)}


def get(gw, token: str | None = None, path: str = "/api/orders") -> httpx.Response:
    headers = dict(HOST)
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    return httpx.get(f"{gw.url}{path}", headers=headers, timeout=10)


def jwt_gateway(start_gateway, echo, port, jwks, trust, **policy_overrides):
    config = policy_config(port, echo().address, [jwt_policy(jwks.url, **policy_overrides)], ["jwt"])
    gw = start_gateway(config, env=trust)
    return gw


def test_valid_token_reaches_the_upstream(start_gateway, echo, port, jwks, trust, signing_key):
    gw = jwt_gateway(start_gateway, echo, port, jwks, trust)
    token = signing_key.token("alice")
    r = wait_for(lambda: (resp := get(gw, token)).status_code == 200 and resp)
    seen = dict(r.json()["headers"])
    assert seen["authorization"] == f"Bearer {token}"
    log = [line for line in gw.access_log() if line["status"] == 200]
    assert log[-1]["jwt_policy"] == "jwt"


def test_missing_and_invalid_tokens_are_401(start_gateway, echo, port, jwks, trust, signing_key):
    gw = jwt_gateway(start_gateway, echo, port, jwks, trust)
    wait_for(lambda: get(gw, signing_key.token()).status_code == 200)

    missing = get(gw)
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert missing.json()["code"] == "unauthorized"

    attacker = SigningKey("k1")
    now = int(time.time())
    header_none = base64.urlsafe_b64encode(json.dumps({"alg": "none", "kid": "k1"}).encode()).rstrip(b"=")
    body = base64.urlsafe_b64encode(json.dumps({"iss": ISSUER, "aud": AUDIENCE, "sub": "x", "exp": now + 60}).encode()).rstrip(b"=")
    hs_input = (
        base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "kid": "k1"}).encode()).rstrip(b"=") + b"." + body
    )
    hs_sig = base64.urlsafe_b64encode(hmac.new(json.dumps(signing_key.jwk()).encode(), hs_input, hashlib.sha256).digest()).rstrip(b"=")
    for bad in [
        attacker.token(),  # forged: same kid, other key
        signing_key.token(aud="billing"),
        signing_key.token(iss="https://evil.e2e.test"),
        signing_key.token(exp=now - 60),
        signing_key.token(nbf=now + 3600),
        signing_key.token(header={"typ": "refresh+jwt"}),
        (header_none + b"." + body + b".").decode(),
        (hs_input + b"." + hs_sig).decode(),
        "not-a-jwt",
    ]:
        r = get(gw, bad)
        assert r.status_code == 401, bad
        assert r.headers["www-authenticate"] == 'Bearer error="invalid_token"'
        assert bad not in r.text


def test_jwt_routes_fail_closed_until_the_first_jwks_fetch(start_gateway, echo, port, jwks, trust, signing_key):
    keys = jwks.keys
    jwks.keys = []  # served, but no usable key: the fetch fails
    gw = jwt_gateway(start_gateway, echo, port, jwks, trust, refresh_seconds=1)
    r = get(gw, signing_key.token())
    assert r.status_code == 503
    assert r.json()["code"] == "jwks_unavailable"
    jwks.keys = keys
    wait_for(lambda: get(gw, signing_key.token()).status_code == 200)


def test_jwks_fetch_verifies_the_certificate(start_gateway, echo, port, jwks, signing_key):
    """Without the test CA in the trust store the fetch must fail TLS
    verification, so the route stays closed."""
    config = policy_config(port, echo().address, [jwt_policy(jwks.url, refresh_seconds=1)], ["jwt"])
    gw = start_gateway(config, env={"SSL_CERT_FILE": "/nonexistent/ca.pem"})
    wait_for(lambda: '"event":"jwks_refresh_failed"' in gw.log_path.read_text())
    failures = [json.loads(line) for line in gw.log_path.read_text().splitlines()
                if '"jwks_refresh_failed"' in line]
    assert failures[0]["reason"] == "tls"
    assert jwks.url not in gw.log_path.read_text()
    assert get(gw, signing_key.token()).status_code == 503
    assert jwks.fetches == 0  # the handshake failed before any request was sent
