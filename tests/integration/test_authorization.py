"""End-to-end authorization: identity extraction from a validated JWT, the `authorization` policy, the
403 `forbidden` answer, the order against rate limits, and the access-log fields."""

from __future__ import annotations

import json

import httpx
import pytest

from jwks_server import SigningKey
from test_policy import HOST, jwks, jwt_policy, limit_policy, policy_config, signing_key, trust, wait_for  # noqa: F401

IDENTITY = {"role_claim": ["realm_access", "roles"], "tenant_claim": "tid", "claims": ["dept"]}


def authz(rule: dict, policy_id: str = "authz") -> dict:
    return {"id": policy_id, "kind": "authorization", **rule}


def call(gw, token: str | None, path: str = "/api/orders") -> httpx.Response:
    headers = dict(HOST)
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    return httpx.get(f"{gw.url}{path}", headers=headers, timeout=10)


def start(start_gateway, echo, port, jwks, trust, policies, bound, identity=IDENTITY):  # noqa: F811
    jwt = jwt_policy(jwks.url, **({"identity": identity} if identity is not None else {}))
    config = policy_config(port, echo().address, [jwt, *policies], bound)
    return start_gateway(config, env=trust)


def ready(gw, signing_key) -> None:  # noqa: F811
    # The first JWKS fetch decides when a token can be validated at all.
    wait_for(lambda: call(gw, signing_key.token("probe", scope="probe")).status_code != 503)


def token(key: SigningKey, sub: str = "alice", **claims) -> str:
    return key.token(sub, **claims)


def test_require_scope_allows_and_forbids(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    gw = start(start_gateway, echo, port, jwks, trust, [authz({"require": {"scopes_any": ["orders:read"]}})],
               ["jwt", "authz"])
    ready(gw, signing_key)
    assert call(gw, token(signing_key, scope="orders:read orders:write")).status_code == 200
    assert call(gw, token(signing_key, scope=["orders:read"])).status_code == 200  # array form
    assert call(gw, token(signing_key, scp="orders:read")).status_code == 200  # the default `scp` claim

    forbidden = call(gw, token(signing_key, scope="orders:write"))
    assert forbidden.status_code == 403
    # The gateway's error shape, as for every refusal it makes itself.
    body = forbidden.json()
    assert set(body) == {"code", "request_id"}
    assert body["code"] == "forbidden"
    assert forbidden.headers["content-type"] == "application/json"
    assert forbidden.headers["cache-control"] == "no-store"
    assert forbidden.headers["x-request-id"] == body["request_id"]
    assert "www-authenticate" not in forbidden.headers  # not an authentication failure
    assert "retry-after" not in forbidden.headers  # not a rate limit
    assert "orders" not in forbidden.text.replace("/orders", "")  # no scope name is echoed
    assert call(gw, token(signing_key)).status_code == 403  # no scope claim at all


def test_authentication_failures_stay_401_not_403(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    gw = start(start_gateway, echo, port, jwks, trust, [authz({"deny": {"scopes_any": ["blocked"]}})],
               ["jwt", "authz"])
    ready(gw, signing_key)
    assert call(gw, None).status_code == 401
    forged = SigningKey("k1")  # same kid, another key: the scopes it claims must not be read
    assert call(gw, forged.token("alice", scope="orders:admin")).status_code == 401
    assert call(gw, "not-a-jwt").status_code == 401


def test_deny_wins_over_require(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    policy = authz({"require": {"scopes_any": ["orders:read"]}, "deny": {"roles_any": ["suspended"]}})
    gw = start(start_gateway, echo, port, jwks, trust, [policy], ["jwt", "authz"])
    ready(gw, signing_key)
    ok = token(signing_key, scope="orders:read", realm_access={"roles": ["viewer"]})
    suspended = token(signing_key, scope="orders:read", realm_access={"roles": ["viewer", "suspended"]})
    assert call(gw, ok).status_code == 200
    assert call(gw, suspended).status_code == 403


def test_a_tenant_cannot_reach_another_tenants_route(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    gw = start(start_gateway, echo, port, jwks, trust, [authz({"require": {"tenants_any": ["acme"]}})],
               ["jwt", "authz"])
    ready(gw, signing_key)
    assert call(gw, token(signing_key, tid="acme")).status_code == 200
    assert call(gw, token(signing_key, tid="globex")).status_code == 403
    assert call(gw, token(signing_key)).status_code == 403  # no tenant claim: the tenant is `default`


def test_a_malformed_identity_claim_is_a_401(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    gw = start(start_gateway, echo, port, jwks, trust, [authz({"deny": {"tenants_any": ["globex"]}})],
               ["jwt", "authz"])
    ready(gw, signing_key)
    # Dropping a value that cannot be read could drop the one a `deny` rule needs: refuse the token.
    assert call(gw, token(signing_key, tid="Not A Slug")).status_code == 401
    assert call(gw, token(signing_key, tid=7)).status_code == 401
    assert call(gw, token(signing_key, scope=["a", 1])).status_code == 401
    assert call(gw, token(signing_key, realm_access={"roles": "admin"})).status_code == 401
    # The log says why, so an operator does not read a bad claim as a forged token: a genuine token whose
    # claims are unreadable is `identity`, a token that fails validation is `invalid`, no token is `missing`.
    assert call(gw, "not-a-jwt").status_code == 401
    assert call(gw, None).status_code == 401
    lines = gw.access_log(until=lambda l: {x.get("auth_reason") for x in l} >= {"identity", "invalid", "missing"})
    reasons = [x["auth_reason"] for x in lines if x["status"] == 401]
    assert reasons.count("identity") == 4
    assert {"identity", "invalid", "missing"} <= set(reasons)
    assert all(x["policy"] == "auth_rejected" and x["error"] == "unauthorized" for x in lines if x["status"] == 401)
    assert all("auth_reason" not in x for x in lines if x["status"] != 401)
    # A claim that could not be read is refused, not written down.
    assert "Not A Slug" not in json.dumps(lines)


def test_consumer_rules_are_qualified_by_the_method(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    policy = authz({"require": {"consumers_any": ["jwt:alice"]}})
    gw = start(start_gateway, echo, port, jwks, trust, [policy], ["jwt", "authz"], identity={})
    ready(gw, signing_key)
    assert call(gw, token(signing_key, "alice")).status_code == 200
    assert call(gw, token(signing_key, "bob")).status_code == 403
    assert call(gw, token(signing_key, "Alice")).status_code == 403  # not a consumer id: it has no consumer


UUID = "123e4567-e89b-12d3-a456-426614174000"


def test_a_lower_case_uuid_subject_is_a_consumer_and_an_upper_case_one_is_not(  # noqa: F811
    start_gateway, echo, port, jwks, trust, signing_key,
):
    # A leading digit is allowed in a consumer id, so the usual identity-provider subject, a
    # lower-case UUID, can be named by a consumer rule. Upper case and other characters are still refused.
    policy = authz({"deny": {"consumers_any": [f"jwt:{UUID}", "jwt:1alice"]}})
    gw = start(start_gateway, echo, port, jwks, trust, [policy], ["jwt", "authz"], identity={})
    ready(gw, signing_key)
    assert call(gw, token(signing_key, UUID)).status_code == 403
    assert call(gw, token(signing_key, "1alice")).status_code == 403
    assert call(gw, token(signing_key, "2alice")).status_code == 200
    assert call(gw, token(signing_key, UUID.upper())).status_code == 200  # no consumer: no rule can name it
    lines = gw.access_log(until=lambda l: any(x.get("consumer_id") == f"jwt:{UUID}" for x in l))
    assert any(x.get("consumer_id") == f"jwt:{UUID}" and x["status"] == 403 for x in lines)
    assert not any(x.get("consumer_id") == f"jwt:{UUID.upper()}" for x in lines)


def test_retained_claims_are_matched_by_value(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    policy = authz({"require": {"claims": [{"name": "dept", "one_of": ["billing", "ops"]}]}})
    gw = start(start_gateway, echo, port, jwks, trust, [policy], ["jwt", "authz"])
    ready(gw, signing_key)
    assert call(gw, token(signing_key, dept="ops")).status_code == 200
    assert call(gw, token(signing_key, dept="hr")).status_code == 403
    assert call(gw, token(signing_key)).status_code == 403


def test_forbidden_requests_spend_no_rate_limit_token(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    # The limit is listed before the authorization policy and holds one token: authorization still runs first.
    policies = [limit_policy("per-consumer", "consumer", 1, 1), authz({"require": {"scopes_any": ["orders:read"]}})]
    gw = start(start_gateway, echo, port, jwks, trust, policies, ["jwt", "per-consumer", "authz"])
    ready(gw, signing_key)
    denied = token(signing_key, scope="other")
    for _ in range(4):
        assert call(gw, denied).status_code == 403
    allowed = token(signing_key, scope="orders:read")
    assert call(gw, allowed).status_code == 200
    assert call(gw, allowed).status_code == 429
    # Another consumer has a bucket of its own.
    assert call(gw, token(signing_key, "bob", scope="orders:read")).status_code == 200


def test_the_access_log_says_who_was_refused(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    policies = [limit_policy("per-consumer", "consumer", 1, 1), authz({"require": {"scopes_any": ["orders:read"]}})]
    gw = start(start_gateway, echo, port, jwks, trust, policies, ["jwt", "authz", "per-consumer"])
    ready(gw, signing_key)
    # Distinctive values: none of them may appear anywhere in the log.
    assert call(gw, token(signing_key, "carol", scope="canary-scope-value", dept="canary-dept-value")).status_code == 403
    assert call(gw, token(signing_key, "dave", scope="orders:read")).status_code == 200
    assert call(gw, token(signing_key, "dave", scope="orders:read")).status_code == 429
    lines = gw.access_log(until=lambda l: sum(1 for x in l if x.get("consumer_id") in ("jwt:carol", "jwt:dave")) >= 3)
    by = {(x["consumer_id"], x["status"]): x for x in lines if x.get("consumer_id") in ("jwt:carol", "jwt:dave")}
    forbidden = by[("jwt:carol", 403)]
    assert (forbidden["error"], forbidden["policy"], forbidden["auth_method"], forbidden["jwt_policy"]) == (
        "forbidden", "forbidden", "jwt", "jwt")
    limited = by[("jwt:dave", 429)]
    assert (limited["policy"], limited["auth_method"]) == ("rate_limited", "jwt")
    # The log carries no scope or claim value, whatever the line.
    for canary in ("canary-scope-value", "canary-dept-value", "orders:read"):
        assert canary not in json.dumps(lines), canary
    # An unauthenticated request carries no identity fields.
    assert call(gw, None).status_code == 401
    anonymous = [x for x in gw.access_log(until=lambda l: any(x["status"] == 401 for x in l)) if x["status"] == 401]
    assert "auth_method" not in anonymous[-1] and "consumer_id" not in anonymous[-1]


def test_every_jwt_route_logs_the_method_and_the_consumer(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    # The two fields are written for every request a `jwt` policy authenticated,
    # also on a route with no `identity` block and no authorization policy (a configuration from before identity extraction).
    gw = start(start_gateway, echo, port, jwks, trust, [], ["jwt"], identity=None)
    ready(gw, signing_key)
    assert call(gw, token(signing_key, "alice", scope="orders:read")).status_code == 200
    lines = gw.access_log(until=lambda l: any(x.get("consumer_id") == "jwt:alice" for x in l))
    line = next(x for x in lines if x.get("consumer_id") == "jwt:alice")
    assert (line["auth_method"], line["jwt_policy"], line["status"]) == ("jwt", "jwt", 200)
    assert "orders:read" not in str(line)  # a consumer, never a claim value


def test_a_route_without_identity_block_reads_no_scopes(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    # Without `identity` nothing is read from the token, so a consumer rule is the only rule that can match.
    gw = start(start_gateway, echo, port, jwks, trust, [authz({"deny": {"consumers_any": ["jwt:mallory"]}})],
               ["jwt", "authz"], identity=None)
    ready(gw, signing_key)
    assert call(gw, token(signing_key, "alice", scope="admin")).status_code == 200
    assert call(gw, token(signing_key, "mallory")).status_code == 403


def test_the_forbidden_metric_and_status_class(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    gw = start(start_gateway, echo, port, jwks, trust, [authz({"require": {"scopes_any": ["a"]}})],
               ["jwt", "authz"])
    ready(gw, signing_key)
    series = 'gatewayd_requests_total{route="api",status_class="4xx",error="forbidden"} '

    def counted() -> int:
        lines = [x for x in httpx.get(gw.metrics_url, timeout=5).text.splitlines() if x.startswith(series)]
        return int(lines[0].rsplit(" ", 1)[1]) if lines else 0

    before = counted()
    assert call(gw, token(signing_key, scope="b")).status_code == 403
    # Metrics are recorded after the response is written, so the counter is polled.
    wait_for(lambda: counted() >= before + 1)


@pytest.mark.parametrize("rule", [{"require": {"scopes_any": ["a"]}}, {"deny": {"roles_any": ["x"]}}])
def test_a_rule_the_jwt_policy_cannot_feed_is_refused_at_start(start_gateway, echo, port, jwks, trust, rule):  # noqa: F811
    jwt = jwt_policy(jwks.url)  # no identity block: scopes and roles are never read
    config = policy_config(port, echo().address, [jwt, authz(rule)], ["jwt", "authz"])
    with pytest.raises(RuntimeError, match="MISSING_DEPENDENCY"):
        start_gateway(config, env=trust)
