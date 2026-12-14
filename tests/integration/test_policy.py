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
    log = [line for line in gw.access_log(until=lambda lines: any(line["status"] == 200 for line in lines))
           if line["status"] == 200]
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
    # `localhost` can resolve to ::1 and 127.0.0.1 in either order, and only
    # 127.0.0.1 listens. The reason of the last address tried is logged, so
    # it is "tls" or, if ::1 comes last, "connect". Either way the fetch
    # failed, and the checks below (no request reached the server, route
    # closed) are what prove verification refused the certificate.
    assert failures[0]["reason"] in ("tls", "connect")
    assert jwks.url not in gw.log_path.read_text()
    assert get(gw, signing_key.token()).status_code == 503
    assert jwks.fetches == 0  # the handshake failed before any request was sent


def test_keys_stay_usable_until_max_stale_then_fail_closed(start_gateway, echo, port, jwks, trust, signing_key):
    gw = jwt_gateway(start_gateway, echo, port, jwks, trust, refresh_seconds=1, max_stale_seconds=4)
    wait_for(lambda: get(gw, signing_key.token()).status_code == 200)
    jwks.stop()
    stopped = time.monotonic()
    # The last fetch was at most ~1.25 s ago: still within max_stale.
    assert get(gw, signing_key.token()).status_code == 200
    r = wait_for(lambda: (resp := get(gw, signing_key.token())).status_code == 503 and resp)
    assert r.json()["code"] == "jwks_unavailable"
    # Cannot fail closed before max_stale minus one refresh interval and tick.
    assert time.monotonic() - stopped >= 2.0


def test_unknown_kid_triggers_an_early_refresh(start_gateway, echo, port, jwks, trust, signing_key):
    # refresh_seconds is an hour: only the unknown-kid trigger can fetch again.
    gw = jwt_gateway(start_gateway, echo, port, jwks, trust, refresh_seconds=3600)
    wait_for(lambda: get(gw, signing_key.token()).status_code == 200)
    fetches = jwks.fetches
    rotated = SigningKey("k2")
    jwks.keys = [signing_key, rotated]
    assert get(gw, rotated.token()).status_code == 401
    wait_for(lambda: get(gw, rotated.token()).status_code == 200)
    assert jwks.fetches == fetches + 1


def test_client_ip_rate_limit(start_gateway, echo, port):
    config = policy_config(port, echo().address, [limit_policy("ip", "client_ip", 1, 5)], ["ip"])
    gw = start_gateway(config)
    started = time.monotonic()
    statuses = [get(gw).status_code for _ in range(12)]
    elapsed = time.monotonic() - started
    allowed = statuses.count(200)
    assert set(statuses) <= {200, 429}
    # At most burst + rate × elapsed (rounded up) requests get through.
    assert 5 <= allowed <= 5 + int(elapsed) + 1
    limited = get(gw)
    if limited.status_code == 429:
        assert limited.json()["code"] == "rate_limited"
        assert int(limited.headers["retry-after"]) >= 1


def test_subject_rate_limits_are_per_subject(start_gateway, echo, port, jwks, trust, signing_key):
    policies = [jwt_policy(jwks.url), limit_policy("per-sub", "jwt_subject", 1, 2)]
    config = policy_config(port, echo().address, policies, ["jwt", "per-sub"])
    gw = start_gateway(config, env=trust)
    alice, bob = signing_key.token("alice"), signing_key.token("bob")
    wait_for(lambda: get(gw, alice).status_code == 200)
    # burst is 2 and the refill is 1/s: requests on loopback take milliseconds,
    # so a 429 comes far before 20 requests. Not an exact index, so a slow
    # runner that lets one refill through still passes.
    statuses = []
    for _ in range(20):
        statuses.append(get(gw, alice).status_code)
        if statuses[-1] == 429:
            break
    assert statuses[-1] == 429, statuses
    assert get(gw, bob).status_code == 200
    # Refused tokens never reach the limiter: no token is 401, not 429.
    assert get(gw).status_code == 401


def test_jwks_refresh_lines_follow_log_level(start_gateway, echo, port, jwks, trust, signing_key):
    """`jwks_refreshed` is an info event: at `warn` it is not written."""
    config = policy_config(port, echo().address, [jwt_policy(jwks.url, refresh_seconds=1)], ["jwt"])
    config["spec"]["telemetry"]["log_level"] = "warn"
    gw = start_gateway(config, env=trust)
    wait_for(lambda: get(gw, signing_key.token()).status_code == 200)
    # Refreshes run one after another, so the first two have finished (and
    # would have logged) once the third reached the server.
    wait_for(lambda: jwks.fetches >= 3)
    text = gw.log_path.read_text()
    assert '"jwks_refreshed"' not in text
    assert gw.event("ready")  # lifecycle lines are never filtered
