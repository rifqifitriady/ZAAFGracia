"""End to end: opaque bearer tokens are checked against a local HTTPS introspection endpoint (E2 spec 6.3).

A real control plane, a real `gatewayd --managed` and `introspection_server.py`. Introspection is managed only
(the client secret is a secret reference), so a standalone node refuses it. The tests cover: active, inactive,
outage with a cached answer, deadline, overload, redirect, body cap, malformed tokens, the miss limiter (leader
only, refunded on a failure, its own log reason), a flood of distinct tokens, a stalled endpoint (more stalled
calls than cores, a stalled handshake, a trickled body), an untrusted certificate, a full cache, ID, refresh and
admin tokens, `required_claims`, what the upstream receives, the response cache, a rotated client secret, a route
that also binds an API key, a snapshot with an unusable `ca_file`, and the rule that no token or secret reaches
an output."""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from cache_upstream import CacheUpstream
from conftest import backend, gatewayd_bin, make_config
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, private_dir, wait_for
from introspection_server import AUDIENCE, ISSUER, IntrospectionServer, active
from oidc_issuer import AUDIENCE as ADMIN_AUDIENCE
from pgcluster import PgServer, postgres_17
from pki import TestCa
from test_api_key import Keys
from upstreams import free_port

__all__ = ["keep_logs_on_failure"]  # fixture

HOST = {"host": "api.localhost"}
CLIENT_SECRET = "zcanary-client-secret-value"
CANARY_TOKEN = "zcanary-token-value"


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture
def cp(pg: PgServer, tmp_path: Path, ca: TestCa) -> Iterator[ControlPlane]:
    control_plane = ControlPlane(pg, tmp_path, ca)
    yield control_plane
    control_plane.stop()


@pytest.fixture
def idp(ca: TestCa) -> Iterator[IntrospectionServer]:
    issued = ca.issue("introspection", ["localhost"])
    server = IntrospectionServer(issued.cert_file, issued.key_file)
    yield server
    server.stop()


class Gateway:
    """A managed node serving one route that is guarded by an introspection policy, and an open route."""

    def __init__(self, cp: ControlPlane, ca: TestCa, idp: IntrospectionServer, echo: Any, set_id: str | None = None) -> None:
        self.cp, self.ca, self.idp, self.echo = cp, ca, idp, echo
        if set_id is None:
            set_id = cp.create_set("payments")
            cp.register("edge-1", set_id)
        self.set_id = set_id
        response = cp.call(
            "POST",
            f"/deployment-sets/{self.set_id}/secrets",
            json={"id": "idp-secret", "kind": "client_secret", "media_type": "application/octet-stream", "value": CLIENT_SECRET},
        )
        assert response.status_code == 201, response.text
        # The node refuses its own control-plane CA bundle as a snapshot path (PATH_NOT_ALLOWED), so the
        # endpoint's CA is a separate file, as an operator's would be.
        self.idp_ca = ca.directory / "idp-ca.pem"
        self.idp_ca.write_bytes(ca.ca_file.read_bytes())
        self.node = ManagedNode(ca, "edge-1", cp.port)
        self.port = free_port()
        self.generation = 0
        self.config: dict[str, Any] = {}

    def policy(self, **overrides: Any) -> dict[str, Any]:
        """The introspection policy of the tests; an override that is `None` removes the field."""
        policy: dict[str, Any] = {
            "id": "intro",
            "kind": "introspection",
            "endpoint": self.idp.url,
            "ca_file": str(self.idp_ca),
            "issuer": ISSUER,
            "audience": AUDIENCE,
            "client_auth": {"type": "client_secret_basic", "client_id": "gateway", "client_secret_ref": "idp-secret"},
            "identity": {},
            "allow_any_authenticated": True,
        }
        policy.update(overrides)
        return {name: value for name, value in policy.items() if value is not None}

    def document(
        self, policies: list[dict[str, Any]], bound: list[str] | None = None, upstream: str | None = None, **spec: Any
    ) -> dict[str, Any]:
        address = upstream if upstream is not None else self.echo("echo-a").address
        config = document(self.port, self.node.socket, [backend("echo-a", address)])
        config["spec"].update(spec)
        config["spec"]["policies"] = policies
        guarded = config["spec"]["routes"][0]
        guarded["policy_ids"] = bound if bound is not None else [policies[0]["id"]]
        open_route = {**guarded, "id": "open-route", "policy_ids": [], "matches": [{"path": {"type": "PathPrefix", "value": "/open"}, "methods": ["GET"]}]}
        config["spec"]["routes"].append(open_route)
        config["metadata"]["name"] = f"introspection-{self.generation + 1}"
        return config

    def propose(self, config: dict[str, Any]) -> int:
        """Publishes `config` and returns its generation, without waiting for the node."""
        self.config = config
        generation, _ = self.cp.publish(self.set_id, config)
        return generation

    def publish(
        self, policies: list[dict[str, Any]], bound: list[str] | None = None, upstream: str | None = None, **spec: Any
    ) -> None:
        self.generation = self.propose(self.document(policies, bound, upstream, **spec))
        wait_for(lambda: self.converged(), 30, "the revision")

    def converged(self) -> bool:
        item = self.cp.node(self.set_id, "edge-1")
        return bool(item["converged"]) and item["active"]["generation"] == self.generation

    def get(self, token: str | None, path: str = "/api/orders", headers: dict[str, str] | None = None) -> httpx.Response:
        headers = {**HOST, **(headers or {})}
        if token is not None:
            headers["authorization"] = f"Bearer {token}"
        return httpx.get(f"http://127.0.0.1:{self.port}{path}", headers=headers, timeout=10)

    def refused_as(self, generation: int) -> dict[str, Any]:
        """The node's answer to `generation` once it is a refusal; the previous revision stays the active one."""
        result = wait_for(
            lambda: (lambda item: item["last_result"] if (item["last_result"] or {}).get("generation") == generation else None)(
                self.cp.node(self.set_id, "edge-1")
            ),
            30,
            "the node's answer",
        )
        assert result["status"] == "nack", result
        return result

    def stop(self) -> None:
        self.node.stop()


@pytest.fixture
def gateway(cp: ControlPlane, ca: TestCa, idp: IntrospectionServer, echo: Any) -> Iterator[Gateway]:
    gw = Gateway(cp, ca, idp, echo)
    yield gw
    gw.stop()


def test_an_active_token_passes_and_the_answer_is_cached(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.tokens["tok-a"] = active("alice", scope="orders:read")
    gateway.publish([gateway.policy()])
    assert gateway.get("tok-a").status_code == 200
    assert gateway.get("tok-a").status_code == 200
    assert idp.calls == 1, "the second call is served from the cache"
    sent = idp.requests[0]
    assert sent["path"] == "/introspect"
    assert sent["content_type"] == "application/x-www-form-urlencoded"
    assert sent["accept"] == "application/json"
    assert sent["body"] == "token=tok-a&token_type_hint=access_token"
    assert sent["authorization"] == "Basic " + base64.b64encode(f"gateway:{CLIENT_SECRET}".encode()).decode()


def test_an_inactive_token_is_refused_with_invalid_token(gateway: Gateway, idp: IntrospectionServer) -> None:
    gateway.publish([gateway.policy()])
    response = gateway.get("unknown-token")
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'
    assert gateway.get("unknown-token").status_code == 401
    assert idp.calls == 1, "the inactive answer is cached for negative_cache_seconds"


def test_a_request_without_a_credential_gets_a_bearer_challenge_and_no_call(gateway: Gateway, idp: IntrospectionServer) -> None:
    gateway.publish([gateway.policy()])
    response = gateway.get(None)
    assert response.status_code == 401 and response.json()["code"] == "unauthorized"
    assert response.headers["www-authenticate"] == "Bearer", "no error attribute: no credential was presented"
    assert idp.calls == 0
    for header in ("Basic dXNlcjpwYXNz", "Bearer"):
        other = httpx.get(f"http://127.0.0.1:{gateway.port}/api/orders", headers={**HOST, "authorization": header}, timeout=10)
        assert other.status_code == 401, header
    assert idp.calls == 0, "a header that is not a bearer token is not a question for the endpoint"


def test_a_token_with_the_wrong_issuer_audience_type_or_lifetime_is_not_active(gateway: Gateway, idp: IntrospectionServer) -> None:
    now = int(time.time())
    idp.tokens["wrong-iss"] = active(iss="https://other.example")
    idp.tokens["wrong-aud"] = active(aud="gateway-control")
    # What the control plane's own identity provider would say of an admin session token: its real issuer and audience.
    assert gateway.cp.issuer is not None
    idp.tokens["admin-shaped"] = active("root", iss=gateway.cp.issuer.issuer, aud=ADMIN_AUDIENCE)
    idp.tokens["an-id-token"] = active(token_type="id_token")
    idp.tokens["a-refresh-token"] = active(token_type="refresh_token")
    idp.tokens["expired"] = active(exp=now - 10)
    idp.tokens["not-yet"] = active(nbf=now + 3600)
    idp.tokens["plain"] = active(token_type="Bearer")
    gateway.publish([gateway.policy()])
    for token in ("wrong-iss", "wrong-aud", "admin-shaped", "an-id-token", "a-refresh-token", "expired", "not-yet"):
        assert gateway.get(token).status_code == 401, token
    assert gateway.get("plain").status_code == 200


def test_scopes_come_from_the_scope_claim(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.tokens["reader"] = active("alice", scope="orders:read profile")
    idp.tokens["writer"] = active("bob", scope="orders:write")
    authz = {"id": "authz", "kind": "authorization", "require": {"scopes_any": ["orders:read"]}}
    gateway.publish([gateway.policy(allow_any_authenticated=None), authz], ["intro", "authz"])
    assert gateway.get("reader").status_code == 200
    assert gateway.get("writer").status_code == 403


def test_an_endpoint_outage_fails_closed_but_a_cached_active_answer_is_honoured(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.tokens["tok-a"] = active("alice")
    idp.tokens["tok-b"] = active("bob")
    gateway.publish([gateway.policy(cache_ttl_seconds=60)])
    assert gateway.get("tok-a").status_code == 200
    idp.stop()
    assert gateway.get("tok-a").status_code == 200, "a cached active answer holds until its own expiry"
    outage = gateway.get("tok-b")
    assert outage.status_code == 503 and outage.json()["code"] == "introspection_unavailable"
    assert gateway.get("tok-c").status_code == 503, "no stale-while-error for a token that was never answered"


def test_the_unavailable_event_is_written_once_per_window_and_not_once_per_request(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.stop()
    gateway.publish([gateway.policy(miss_limit_per_ip=1000)])
    for n in range(20):
        assert gateway.get(f"outage-{n}").status_code == 503
    asked = 20

    def refusals_logged() -> int:
        return sum(1 for line in gateway.node.lines() if line.get("auth_reason") == "unavailable")

    # An event is written while its request is handled and the request's own log line after it: once the line of
    # the last refusal is read, an event that a refusal wrongly wrote is read too.
    wait_for(lambda: refusals_logged() == asked, 10, "the log lines of the refusals")
    first = gateway.node.events("introspection_unavailable")
    assert len(first) == 1, f"twenty refusals inside the window wrote {len(first)} events"
    assert first[0]["policy_id"] == "intro"
    started = time.monotonic()
    # The window is ten seconds: a request after it writes the next event. Keep asking until it does.
    def next_event() -> bool:
        nonlocal asked
        gateway.get("outage-later")
        asked += 1
        return len(gateway.node.events("introspection_unavailable")) >= 2

    wait_for(next_event, 30, "the event of the next window")
    assert time.monotonic() - started >= 5, "the second event came inside the window"
    for n in range(10):
        gateway.get(f"outage-again-{n}")
    asked += 10
    wait_for(lambda: refusals_logged() == asked, 10, "the log lines of the burst")
    assert len(gateway.node.events("introspection_unavailable")) == 2, "a burst inside the second window wrote more"


@pytest.mark.parametrize("behaviour", ["redirect", "oversize", "bad_json", "not_json", "status"])
def test_a_misbehaving_endpoint_makes_the_route_unavailable(gateway: Gateway, idp: IntrospectionServer, behaviour: str) -> None:
    idp.tokens["tok-a"] = active("alice")
    idp.behaviour = behaviour
    gateway.publish([gateway.policy()])
    response = gateway.get("tok-a")
    assert response.status_code == 503 and response.json()["code"] == "introspection_unavailable"
    assert idp.redirect_followed == 0, "a redirect is never followed"
    assert [request["path"] for request in idp.requests] == ["/introspect"], "one call, and no request went anywhere else"
    idp.behaviour = "ok"
    assert gateway.get("tok-a").status_code == 200, "nothing was cached from the failure"


def test_one_deadline_covers_the_whole_call(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.tokens["tok-a"] = active("alice")
    idp.latency = 3.0
    gateway.publish([gateway.policy(timeout_ms=300)])
    started = time.monotonic()
    response = gateway.get("tok-a")
    elapsed = time.monotonic() - started
    assert response.status_code == 503 and response.json()["code"] == "introspection_unavailable"
    assert 0.25 <= elapsed < 1.5, "the 503 came from the deadline, not from a fast failure"
    assert idp.calls == 1, "the request reached the endpoint and was cut there"


def test_the_total_deadline_of_the_route_ends_the_wait_for_the_endpoint(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.tokens["tok-a"] = active("alice")
    idp.latency = 4.0
    config = gateway.document([gateway.policy(timeout_ms=5000)])
    config["spec"]["routes"][0]["total_timeout_ms"] = 1000
    gateway.generation = gateway.propose(config)
    wait_for(lambda: gateway.converged(), 30, "the revision")
    started = time.monotonic()
    response = gateway.get("tok-a")
    elapsed = time.monotonic() - started
    assert response.status_code == 504 and response.json()["code"] == "deadline_exceeded"
    assert 0.9 <= elapsed < 2.5, "the wait ended with the route's total deadline, not with the policy's timeout"
    assert idp.calls == 1
    # The request was cut before it was authenticated, so its access log line names no policy outcome.
    wait_for(lambda: any(line.get("status") == 504 for line in gateway.node.lines()), 10, "the access log line of the cut request")
    cut = [line for line in gateway.node.lines() if line.get("status") == 504]
    assert len(cut) == 1 and "policy" in cut[0] and cut[0]["policy"] is None and cut[0]["deadline_exceeded"] is True
    assert gateway.get(None, "/open/x").status_code == 200
    # The cut request did not cancel the call: it ends, caches its answer, and the next
    # request for the token is answered from the cache without another call.
    wait_for(lambda: gateway.get("tok-a").status_code == 200, 15, "the answer of the call that outlived its request")
    assert idp.calls == 1, "the endpoint was asked once, not once per request"


def test_malformed_tokens_are_refused_without_a_call(gateway: Gateway, idp: IntrospectionServer) -> None:
    gateway.publish([gateway.policy()])
    assert gateway.get("a" * 4097).status_code == 401
    assert gateway.get("bad$token").status_code == 401
    assert gateway.get("a" * 4096).status_code == 401  # the longest token is still a call, to an unknown token
    assert idp.calls == 1, "only the 4096 byte token reached the endpoint"


def test_distinct_unknown_tokens_are_limited_per_client_ip(gateway: Gateway, idp: IntrospectionServer) -> None:
    gateway.publish([gateway.policy(miss_limit_per_ip=5)])
    codes = [gateway.get(f"unknown-{n}").status_code for n in range(9)]
    assert codes[:5] == [401] * 5
    assert set(codes[5:]) == {429}
    assert idp.calls == 5, "the limited requests made no outbound call"
    limited = gateway.get("unknown-last")
    assert limited.json()["code"] == "rate_limited"
    assert gateway.get(None, "/open/x").status_code == 200, "an open route is not charged"


def test_calls_beyond_max_in_flight_get_an_immediate_503_and_other_routes_keep_their_latency(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.behaviour = "stall"
    gateway.publish([gateway.policy(max_in_flight=2, timeout_ms=5000, miss_limit_per_ip=1000)])
    results: list[httpx.Response] = []
    threads = [threading.Thread(target=lambda n=n: results.append(gateway.get(f"slow-{n}"))) for n in range(2)]
    for thread in threads:
        thread.start()
    try:
        wait_for(lambda: idp.calls == 2, 10, "two calls in flight")
        started = time.monotonic()
        refused = gateway.get("third")
        assert refused.status_code == 503 and refused.json()["code"] == "introspection_unavailable"
        assert time.monotonic() - started < 2.0, "no queue: the third call is refused at once"
        assert idp.calls == 2
        opened = time.monotonic()
        assert gateway.get(None, "/open/x").status_code == 200
        assert time.monotonic() - opened < 2.0, "a stalled endpoint does not slow other routes"
    finally:
        idp.hold.set()
        for thread in threads:
            thread.join(15)
    assert len(results) == 2


def test_a_full_cache_of_live_entries_keeps_them_and_verifies_a_new_token_uncached(gateway: Gateway, idp: IntrospectionServer) -> None:
    for n in range(102):
        idp.tokens[f"tok-{n}"] = active(f"user-{n}")
    gateway.publish([gateway.policy(max_cache_entries=100, miss_limit_per_ip=1000, cache_ttl_seconds=60)])
    for n in range(100):
        assert gateway.get(f"tok-{n}").status_code == 200
    assert idp.calls == 100
    assert gateway.get("tok-100").status_code == 200 and gateway.get("tok-100").status_code == 200
    assert idp.calls == 102, "the 101st token is verified every time: the cache is full of live entries"
    assert gateway.get("tok-0").status_code == 200 and idp.calls == 102, "a cached token still hits"


def gateway_outputs(gateway: Gateway, tmp_path: Path) -> dict[str, bytes]:
    """Everything the tests of redaction search: the node's own outputs, what the control plane kept, what the
    command line tools print for the document that is served, and what the node said when it refused one."""
    document_file = tmp_path / "served.json"
    document_file.write_text(json.dumps(gateway.config))
    tools = {
        "check": subprocess.run([str(gatewayd_bin()), "check", "--config", str(document_file), "--output", "json"], capture_output=True, timeout=30),
        "explain": subprocess.run(
            [
                str(gatewayd_bin()), "explain", "--config", str(document_file), "--host", "api.localhost", "--method", "GET",
                "--path", "/api/orders", "--header", f"Authorization: Bearer {CANARY_TOKEN}", "--output", "json",
            ],
            capture_output=True,
            timeout=30,
        ),
    }
    outputs = {
        "node stderr": gateway.node.log_path.read_bytes(),
        "metrics": gateway.node.metrics().encode(),
        "status": repr(gateway.node.status()).encode(),
        "managed status": repr(gateway.node.managed()).encode(),
        "distributor log": gateway.cp.distributor_log().encode(),
        "control plane log": (gateway.cp.workdir / "api.stderr").read_bytes(),
        "node answer": repr(gateway.cp.nodes(gateway.set_id)).encode(),
    }
    for name, run in tools.items():
        assert run.returncode in (0, 1, 2), (name, run.stderr)
        outputs[f"gatewayd {name}"] = run.stdout + run.stderr
    with psycopg.connect(gateway.cp.dsn, autocommit=True) as conn:
        outputs["audit rows"] = repr(conn.execute("SELECT * FROM audit_log").fetchall()).encode()
    return outputs


def test_no_token_and_no_secret_reaches_an_output(gateway: Gateway, idp: IntrospectionServer, tmp_path: Path) -> None:
    idp.tokens[CANARY_TOKEN] = active("alice")
    gateway.publish([gateway.policy()])
    assert gateway.get(CANARY_TOKEN).status_code == 200
    assert gateway.get(CANARY_TOKEN + "-unknown").status_code == 401
    assert gateway.get(CANARY_TOKEN + "-" + "a" * 5000).status_code == 401
    idp.behaviour = "bad_json"
    assert gateway.get(CANARY_TOKEN + "-bad").status_code == 503
    idp.stop()
    assert gateway.get(CANARY_TOKEN + "-outage").status_code == 503
    # A refused snapshot says why in its own message: that message is searched too.
    refused = gateway.propose(gateway.document([gateway.policy(ca_file=str(tmp_path.parent / "elsewhere" / "ca.pem"))]))
    answer = gateway.refused_as(refused)
    assert answer["errors"], answer
    outputs = gateway_outputs(gateway, tmp_path)
    outputs["nack message"] = repr(answer).encode()
    basic = base64.b64encode(f"gateway:{CLIENT_SECRET}".encode())
    for name, output in outputs.items():
        assert CANARY_TOKEN.encode() not in output, f"a token is in the {name}"
        assert CLIENT_SECRET.encode() not in output, f"the client secret is in the {name}"
        assert basic not in output, f"the Basic credential is in the {name}"
    assert outputs["gatewayd check"] and outputs["gatewayd explain"], "the tools printed nothing, so there was nothing to search"


def test_the_metrics_and_the_access_log_name_the_outcome(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.tokens["tok-a"] = active("alice")
    gateway.publish([gateway.policy()])
    gateway.get("tok-a")
    gateway.get("tok-a")
    gateway.get("nobody")
    metrics = gateway.node.metrics()
    assert 'gatewayd_introspection_requests_total{policy="intro",outcome="active"} 1' in metrics
    assert 'gatewayd_introspection_requests_total{policy="intro",outcome="hit"} 1' in metrics
    assert 'gatewayd_introspection_requests_total{policy="intro",outcome="inactive"} 1' in metrics
    assert 'gatewayd_introspection_cache_entries{policy="intro"}' in metrics
    wait_for(lambda: any(line.get("auth_method") == "introspection" for line in gateway.node.lines()), 10, "the access log line")
    wait_for(lambda: any(line.get("auth_reason") == "inactive" for line in gateway.node.lines()), 10, "the refusal in the access log")
    lines = gateway.node.lines()
    assert {line.get("consumer_id") for line in lines if line.get("auth_method") == "introspection"} == {"introspection:alice"}
    reasons = {line["auth_reason"] for line in lines if "auth_reason" in line}  # only a refused 401 has one
    assert reasons == {"inactive"}


def test_the_series_of_a_removed_policy_leave_the_metrics_when_the_node_acknowledges_the_revision(
    gateway: Gateway, idp: IntrospectionServer
) -> None:
    idp.tokens["tok-a"] = active("alice")
    gateway.publish([gateway.policy()])
    assert gateway.get("tok-a").status_code == 200
    assert 'gatewayd_introspection_requests_total{policy="intro",outcome="active"} 1' in gateway.node.metrics()
    # The same route without the policy: the node acknowledges the revision, and the policy's series go with it.
    gateway.publish([], [])
    def series() -> list[str]:
        return [line for line in gateway.node.metrics().splitlines() if line.startswith("gatewayd_introspection_") and 'policy="intro"' in line]

    wait_for(lambda: not series(), 10, "the series of the removed policy to leave the metrics")
    assert gateway.get("anything").status_code == 200, "the route is open now"
    assert idp.calls == 1


def test_a_node_that_cannot_reach_the_endpoint_still_serves_its_open_routes(gateway: Gateway, idp: IntrospectionServer) -> None:
    gateway.publish([gateway.policy()])
    idp.stop()
    assert gateway.get("anything").status_code == 503
    assert gateway.get(None, "/open/x").status_code == 200
    assert gateway.node.ready()[0] == 200, "the endpoint is not a readiness dependency"


def test_a_certificate_of_another_ca_or_for_another_name_is_never_trusted_and_nothing_is_sent(gateway: Gateway, tmp_path: Path) -> None:
    other_directory = tmp_path / "other-ca"
    other_directory.mkdir()
    other = TestCa(other_directory, name="Another CA")
    cases = {"other_ca": other.issue("untrusted", ["localhost"]), "other_name": gateway.ca.issue("misnamed", ["idp.other.example"])}
    for number, (label, issued) in enumerate(cases.items(), start=1):
        server = IntrospectionServer(issued.cert_file, issued.key_file)
        try:
            server.tokens["tok-a"] = active("alice")
            gateway.publish([gateway.policy(endpoint=server.url)])
            response = gateway.get("tok-a")
            assert response.status_code == 503 and response.json()["code"] == "introspection_unavailable", label
            assert server.requests == [], f"{label}: the handshake must fail before a token or a secret is sent"
            # One line per case: the line of the first case cannot stand in for the second.
            wait_for(
                lambda: sum(1 for line in gateway.node.lines() if line.get("auth_reason") == "unavailable") == number,
                10,
                f"the log reason of {label}",
            )
        finally:
            server.stop()


def test_a_stalled_tls_handshake_and_a_trickled_body_both_end_at_the_deadline(gateway: Gateway, idp: IntrospectionServer) -> None:
    # A listener that accepts and never speaks: the TLS handshake stalls. It must cost the deadline, not more.
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(16)
    try:
        gateway.publish([gateway.policy(endpoint=f"https://localhost:{silent.getsockname()[1]}/introspect", timeout_ms=500)])
        started = time.monotonic()
        assert gateway.get("tok-a").status_code == 503
        assert 0.4 <= time.monotonic() - started < 2.0, "the stalled handshake took the deadline"
        assert gateway.get(None, "/open/x").status_code == 200
    finally:
        silent.close()
    # The head arrives at once and the body one byte every 200 ms.
    idp.behaviour = "trickle"
    gateway.publish([gateway.policy(timeout_ms=500)])
    started = time.monotonic()
    assert gateway.get("tok-b").status_code == 503
    assert 0.4 <= time.monotonic() - started < 2.0, "one deadline covers the body too"
    assert idp.calls == 1, "the request reached the endpoint and the body was cut"


def test_stalled_calls_beyond_the_core_count_leave_an_open_route_fast(gateway: Gateway, idp: IntrospectionServer) -> None:
    # More stalled calls than the node has cores: a call that blocked a worker thread (DNS, a connect) would
    # starve the open route at this count.
    calls = (os.cpu_count() or 4) + 3
    idp.behaviour = "stall"
    gateway.publish([gateway.policy(max_in_flight=calls + 4, timeout_ms=5000, miss_limit_per_ip=1000)])
    results: list[httpx.Response] = []
    threads = [threading.Thread(target=lambda n=n: results.append(gateway.get(f"stuck-{n}"))) for n in range(calls)]
    for thread in threads:
        thread.start()
    try:
        wait_for(lambda: idp.calls == calls, 20, "every call in flight")
        for _ in range(3):
            opened = time.monotonic()
            assert gateway.get(None, "/open/x").status_code == 200
            assert time.monotonic() - opened < 2.0
        # The probes only prove isolation while the calls are still pending: none has ended at the deadline yet.
        assert not results, "a stalled call ended before the probes did, so they ran against an idle node"
        assert idp.in_flight == calls, "the endpoint still holds every call"
    finally:
        idp.hold.set()
        for thread in threads:
            thread.join(15)
    assert len(results) == calls


def test_concurrent_requests_for_one_unknown_token_make_one_call_and_charge_one_miss(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.latency = 1.0
    gateway.publish([gateway.policy(miss_limit_per_ip=2)])
    results: list[httpx.Response] = []
    start = threading.Barrier(8)

    def ask() -> None:
        start.wait(10)
        results.append(gateway.get("same-unknown"))

    threads = [threading.Thread(target=ask) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert sorted(r.status_code for r in results) == [401] * 8, "the followers wait for the leader and share its answer"
    assert idp.calls == 1
    metrics = gateway.node.metrics()
    # A request that was answered by the negative cache instead would be a `hit`, so this counts the waiters.
    assert 'gatewayd_introspection_requests_total{policy="intro",outcome="coalesced"} 7' in metrics
    assert 'gatewayd_introspection_requests_total{policy="intro",outcome="inactive"} 1' in metrics
    assert 'outcome="hit"' not in metrics
    idp.latency = 0.0
    assert gateway.get("another-unknown").status_code == 401, "one miss was charged of two, so one is left"


def test_an_outage_is_a_503_and_never_a_429_because_a_failed_call_gives_its_miss_back(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.behaviour = "status"
    gateway.publish([gateway.policy(miss_limit_per_ip=3)])
    codes = [gateway.get(f"unknown-{n}").status_code for n in range(9)]
    assert codes == [503] * 9
    assert idp.calls == 9
    idp.behaviour = "ok"
    assert gateway.get("after-the-outage").status_code == 401, "the budget is whole again"


def test_the_miss_limiter_is_logged_as_its_own_reason_and_is_not_a_route_rate_limit(gateway: Gateway, idp: IntrospectionServer) -> None:
    gateway.publish([gateway.policy(miss_limit_per_ip=2)])
    responses = [gateway.get(f"unknown-{n}") for n in range(4)]
    assert [r.status_code for r in responses] == [401, 401, 429, 429]
    assert responses[2].json()["code"] == "rate_limited" and int(responses[2].headers["retry-after"]) >= 1
    wait_for(lambda: sum(1 for line in gateway.node.lines() if line.get("auth_reason") == "limited") == 2, 10, "the log reason")
    limited = [line for line in gateway.node.lines() if line.get("auth_reason") == "limited"]
    assert {line.get("policy") for line in limited} == {"auth_rejected"}, "the miss limiter is an authentication refusal"
    assert not [line for line in gateway.node.lines() if line.get("policy") == "rate_limited"], "a route rate limit was logged"
    metrics = gateway.node.metrics()
    assert 'gatewayd_auth_rejections_total{route="api",reason="limited"} 2' in metrics
    route_limited = [line for line in metrics.splitlines() if line.startswith("gatewayd_rate_limited_total{")]
    assert all(line.endswith(" 0") for line in route_limited), "the route rate limit counter is not touched"


def test_required_claims_refuse_a_token_kind_the_provider_names_in_a_member_of_its_own(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.tokens["cognito-access"] = active("alice", token_use="access")
    idp.tokens["cognito-id"] = active("alice", token_use="id")
    idp.tokens["keycloak-bearer"] = active("bob", typ="Bearer")
    idp.tokens["keycloak-id"] = active("bob", typ="ID")
    idp.tokens["no-kind"] = active("carol")
    gateway.publish([gateway.policy(required_claims=[{"name": "token_use", "one_of": ["access"]}])])
    assert gateway.get("cognito-access").status_code == 200
    assert gateway.get("cognito-id").status_code == 401
    assert gateway.get("no-kind").status_code == 401, "a member that is missing does not match"
    gateway.publish([gateway.policy(required_claims=[{"name": "typ", "one_of": ["Bearer", "Refresh-not-allowed"]}])])
    assert gateway.get("keycloak-bearer").status_code == 200
    assert gateway.get("keycloak-id").status_code == 401


def upstream_headers(response: httpx.Response) -> dict[str, str]:
    return {name: value for name, value in response.json()["headers"]}


def test_the_upstream_gets_the_credential_and_the_identity_headers_the_policy_says(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.tokens["tok-a"] = active("alice", scope="orders:read orders:write", tid="acme")
    idp.tokens["odd-sub"] = active("Not A Slug!")
    spoof = {"x-zaaf-auth-consumer": "introspection:root", "x-zaaf-auth-method": "jwt"}
    gateway.publish([gateway.policy(identity={"forward": True, "tenant_claim": "tid"})])
    seen = upstream_headers(gateway.get("tok-a", headers=spoof))
    assert seen["authorization"] == "Bearer tok-a", "the credential is forwarded unless the policy says otherwise"
    assert seen["x-zaaf-auth-method"] == "introspection" and seen["x-zaaf-auth-consumer"] == "introspection:alice"
    assert seen["x-zaaf-auth-tenant"] == "acme" and seen["x-zaaf-auth-scopes"] == "orders:read orders:write"
    odd = gateway.get("odd-sub", headers=spoof)
    assert odd.status_code == 200
    names = upstream_headers(odd)
    assert "x-zaaf-auth-consumer" not in names, "a subject that is not a slug names no consumer, and a spoofed one is removed"
    gateway.publish([gateway.policy(identity={"forward": True}, forward_credential=False)])
    seen = upstream_headers(gateway.get("tok-a", headers={"x-zaaf-auth-consumer": "introspection:root"}))
    assert "authorization" not in seen and seen["x-zaaf-auth-consumer"] == "introspection:alice"
    gateway.publish([gateway.policy()])
    seen = upstream_headers(gateway.get("tok-a", headers=spoof))
    assert not [name for name in seen if name.startswith("x-zaaf-auth")], "nothing is set when the policy does not forward"


def test_an_authenticated_request_is_never_served_from_or_stored_in_the_response_cache(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.tokens["tok-a"] = active("alice")
    upstream = CacheUpstream()
    try:
        gateway.publish(
            [gateway.policy(), {"id": "cache", "kind": "response_cache"}],
            ["intro", "cache"],
            upstream=upstream.address,
            response_cache_store={},
        )
        assert gateway.get("tok-a", "/api/item").status_code == 200
        assert gateway.get("tok-a", "/api/item").status_code == 200
        assert upstream.count("/api/item") == 2, "a request with a credential bypasses the cache, as on a jwt route"
        assert gateway.get(None, "/api/item").status_code == 401, "and nothing stored for it can answer an anonymous request"
    finally:
        upstream.close()


def test_a_rotated_client_secret_is_used_on_the_next_call_and_the_old_one_never_again(gateway: Gateway, idp: IntrospectionServer) -> None:
    idp.tokens["tok-a"] = active("alice")
    idp.tokens["tok-b"] = active("bob")
    gateway.publish([gateway.policy()])
    assert gateway.get("tok-a").status_code == 200
    old = "Basic " + base64.b64encode(f"gateway:{CLIENT_SECRET}".encode()).decode()
    assert idp.requests[-1]["authorization"] == old
    new_secret = "zcanary-rotated-secret-value"
    response = gateway.cp.call(
        "POST", f"/deployment-sets/{gateway.set_id}/secrets/idp-secret/versions", json={"media_type": "application/octet-stream", "value": new_secret}
    )
    assert response.status_code == 201, response.text
    gateway.publish([gateway.policy()])  # the same policy: only its pin moved
    assert gateway.get("tok-b").status_code == 200
    assert idp.requests[-1]["authorization"] == "Basic " + base64.b64encode(f"gateway:{new_secret}".encode()).decode()
    before = idp.calls
    gateway.get("tok-c")
    gateway.get("tok-d")
    assert idp.calls == before + 2
    assert all(request["authorization"] != old for request in idp.requests[before - 1 :]), "the old secret is never sent again"


def test_a_snapshot_with_an_unusable_ca_file_is_refused_and_the_previous_revision_keeps_serving(
    gateway: Gateway, idp: IntrospectionServer
) -> None:
    idp.tokens["tok-a"] = active("alice")
    idp.tokens["tok-b"] = active("bob")
    gateway.publish([gateway.policy()])
    assert gateway.get("tok-a").status_code == 200
    working = gateway.generation

    outside = private_dir("zgo-") / "ca.pem"  # a real CA file, in a directory the node may not read
    outside.write_bytes(gateway.idp_ca.read_bytes())
    unreadable = gateway.ca.directory / "unreadable-ca.pem"
    unreadable.write_bytes(gateway.idp_ca.read_bytes())
    unreadable.chmod(0)
    missing = gateway.ca.directory / "missing-ca.pem"
    cases = [("outside the allowed roots", outside), ("unreadable", unreadable), ("missing", missing)]
    if os.geteuid() == 0:  # root reads a file whatever its mode, so the file is not unreadable to the node
        cases = [case for case in cases if case[1] is not unreadable]
    try:
        for label, path in cases:
            refused = gateway.propose(gateway.document([gateway.policy(ca_file=str(path))]))
            answer = gateway.refused_as(refused)
            assert [error["pointer"] for error in answer["errors"]] == ["/spec/policies/0/ca_file"], (label, answer)
            item = gateway.cp.node(gateway.set_id, "edge-1")
            assert item["active"]["generation"] == working and not item["converged"], label
            assert gateway.get("tok-b").status_code == 200, f"{label}: the previous revision serves a token it never saw"
            assert gateway.get("tok-a").status_code == 200, label
            assert gateway.node.ready()[0] == 200, label
    finally:
        unreadable.chmod(0o600)


def test_a_route_that_binds_an_api_key_and_an_introspection_policy_needs_every_credential_that_is_presented(
    cp: ControlPlane, ca: TestCa, idp: IntrospectionServer, echo: Any
) -> None:
    keys = Keys(cp)
    keys.consumer("acme", ["orders:read"])
    acme = keys.key("acme")
    gateway = Gateway(cp, ca, idp, echo, set_id=keys.set_id)
    try:
        idp.tokens["tok-a"] = active("alice")
        gateway.publish(
            [
                {"id": "partners-key", "kind": "api_key", "credential_set": "partners", "allow_any_authenticated": True},
                gateway.policy(),
            ],
            ["partners-key", "intro"],
            credential_sets=[{"id": "partners", "kind": "api_key", "max_stale_seconds": 600}],
        )
        key = {"x-api-key": acme["key"]}
        wait_for(lambda: gateway.get(None, headers=key).status_code == 200, 15, "the key to be accepted")
        assert gateway.get(None, headers=key).status_code == 200, "a valid key and no bearer token"
        assert idp.calls == 0, "no bearer token, so nothing to ask"
        refused = gateway.get("unknown-token", headers=key)
        assert refused.status_code == 401, "a valid key does not hide an inactive token"
        assert refused.headers["www-authenticate"] == 'Bearer error="invalid_token"'
        assert gateway.get("tok-a", headers=key).status_code == 200, "both credentials verify"
        idp.stop()
        outage = gateway.get("another-token", headers=key)
        assert outage.status_code == 503 and outage.json()["code"] == "introspection_unavailable", "a valid key with the endpoint down"
        assert gateway.get(None, headers=key).status_code == 200, "the key alone does not need the endpoint"
        assert gateway.get(None).status_code == 401, "no credential at all"
    finally:
        gateway.stop()


def test_a_request_without_a_credential_gets_one_challenge_per_bound_method(
    cp: ControlPlane, ca: TestCa, idp: IntrospectionServer, echo: Any
) -> None:
    keys = Keys(cp)
    gateway = Gateway(cp, ca, idp, echo, set_id=keys.set_id)
    try:
        gateway.publish(
            [
                {"id": "partners-key", "kind": "api_key", "credential_set": "partners", "allow_any_authenticated": True},
                gateway.policy(),
            ],
            ["partners-key", "intro"],
            credential_sets=[{"id": "partners", "kind": "api_key", "max_stale_seconds": 600}],
        )
        wait_for(lambda: gateway.get(None).status_code == 401, 15, "the key set to reach the node")
        challenges = gateway.get(None).headers.get_list("www-authenticate")
        assert challenges == ["Bearer", 'ApiKey header="x-api-key"'], challenges
    finally:
        gateway.stop()


def test_a_standalone_node_refuses_an_introspection_policy(ca: TestCa, echo: Any, port: int, tmp_path: Path) -> None:
    config = make_config(port, [backend("echo-a", echo("echo-a").address)])
    config["spec"]["policies"] = [
        {
            "id": "intro",
            "kind": "introspection",
            "endpoint": "https://localhost:9/introspect",
            "ca_file": str(ca.ca_file),
            "issuer": ISSUER,
            "audience": AUDIENCE,
            "client_auth": {"type": "client_secret_basic", "client_id": "gateway", "client_secret_ref": "idp-secret"},
            "identity": {},
            "allow_any_authenticated": True,
        }
    ]
    config["spec"]["routes"][0]["policy_ids"] = ["intro"]
    path = tmp_path / "standalone.json"
    path.write_text(json.dumps(config))
    run = subprocess.run([str(gatewayd_bin()), "serve", "--config", str(path), "--output", "json"], capture_output=True, text=True, timeout=30)
    assert run.returncode != 0
    assert "CAPABILITY_UNAVAILABLE" in run.stderr + run.stdout
