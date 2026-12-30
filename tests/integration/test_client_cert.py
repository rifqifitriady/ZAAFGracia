"""Downstream client certificates: the listener's `client_auth`, the `client_cert` policy that maps a
verified certificate to a consumer, per-request expiry and revocation, trust-bundle changes on a live
connection, and the end of session resumption. Static form only: the mappings are in the document."""

from __future__ import annotations

import datetime as dt
import json
import socket
import ssl
import time

import httpx
import pytest

from conftest import backend, gatewayd_bin, make_config
from pki import Issued, TestCa

HOST = {"host": "api.localhost"}
TLS_FAILURES = (httpx.TransportError, ssl.SSLError, OSError)


def listener_tls(issued: Issued) -> dict:
    return {"certificate_file": str(issued.cert_file), "private_key_file": str(issued.key_file)}


def mapping(issued: Issued | None = None, **fields) -> dict:
    row = {"consumer": "orders", "tenant": "acme", "scopes": ["orders:read"]}
    row.update(fields)
    return row


def mtls_config(port: int, upstream: str, server: Issued, ca_file, *, mappings: list[dict], mode="optional",
                depth: int | None = None, revoked: list[dict] | None = None, forward=False) -> dict:
    """An HTTPS listener that asks for client certificates; `/api` needs a mapped certificate with the scope
    `orders:read`, `/open` binds no policy."""
    config = make_config(port, [backend("echo", upstream)], tls=listener_tls(server))
    spec = config["spec"]
    auth = {"mode": mode, "ca_file": str(ca_file)}
    if depth is not None:
        auth["max_chain_depth"] = depth
    spec["listeners"][0]["client_auth"] = auth
    cert_policy = {"id": "mtls", "kind": "client_cert", "mappings": mappings}
    if revoked:
        cert_policy["revoked"] = revoked
    if forward:
        cert_policy["identity"] = {"forward": True}
    spec["policies"] = [
        cert_policy,
        {"id": "authz", "kind": "authorization", "require": {"scopes_any": ["orders:read"]}},
    ]
    spec["routes"][0]["policy_ids"] = ["mtls", "authz"]
    open_route = json.loads(json.dumps(spec["routes"][0]))
    open_route.update(id="open", policy_ids=[])
    open_route["matches"][0]["path"]["value"] = "/open"
    spec["routes"].append(open_route)
    return config


def client(server_ca: TestCa, issued: Issued | None = None, *, max_version: ssl.TLSVersion | None = None) -> httpx.Client:
    context = ssl.create_default_context(cafile=str(server_ca.ca_file))
    if issued is not None:
        context.load_cert_chain(str(issued.cert_file), str(issued.key_file))
    if max_version is not None:
        context.maximum_version = max_version
    return httpx.Client(verify=context, timeout=10)


def get(c: httpx.Client, gw, path: str = "/api/x") -> httpx.Response:
    return c.get(f"{gw.url}{path}", headers=HOST)


@pytest.fixture
def pki(tmp_path):
    """The listener's own CA and certificate, and a client CA with a second one for rotation."""
    server_ca = TestCa(tmp_path, "server test CA")
    server = server_ca.issue("gateway", ["api.localhost", "127.0.0.1"])
    clients = TestCa(tmp_path, "client test CA")
    return server_ca, server, clients


def bundle(path, *cas: TestCa) -> None:
    path.write_bytes(b"".join(ca.cert.public_bytes(ssl_serialization()) for ca in cas))


def ssl_serialization():
    from cryptography.hazmat.primitives import serialization

    return serialization.Encoding.PEM


@pytest.mark.parametrize("kind", ["san_uri", "san_dns", "spki_sha256"])
def test_each_mapping_kind_authenticates_and_the_identity_reaches_the_upstream(start_gateway, echo, port, pki, kind):
    server_ca, server, clients = pki
    partner = clients.issue_client("partner", ["spiffe://acme/orders"], dns=["orders.acme.test"])
    value = {"san_uri": "spiffe://acme/orders", "san_dns": "orders.acme.test", "spki_sha256": partner.spki_sha256}[kind]
    gw = start_gateway(mtls_config(port, echo().address, server, clients.ca_file,
                                   mappings=[mapping(**{kind: value})], forward=True))
    with client(server_ca, partner) as c:
        r = get(c, gw)
    assert r.status_code == 200
    seen = dict(r.json()["headers"])
    assert seen["x-zaaf-auth-method"] == "client_cert"
    assert seen["x-zaaf-auth-consumer"] == "client_cert:orders"
    assert seen["x-zaaf-auth-tenant"] == "acme"
    assert seen["x-zaaf-auth-scopes"] == "orders:read"
    line = gw.access_log()[-1]
    assert (line["auth_method"], line["consumer_id"], line["status"]) == ("client_cert", "client_cert:orders", 200)


def test_no_certificate_is_401_on_a_bound_route_and_free_on_another(start_gateway, echo, port, pki):
    server_ca, server, clients = pki
    partner = clients.issue_client("partner", ["spiffe://acme/orders"])
    gw = start_gateway(mtls_config(port, echo().address, server, clients.ca_file,
                                   mappings=[mapping(san_uri="spiffe://acme/orders")]))
    with client(server_ca) as c:
        refused = get(c, gw)
        assert refused.status_code == 401
        assert refused.json()["code"] == "unauthorized"
        assert "www-authenticate" not in refused.headers
        assert get(c, gw, "/open/x").status_code == 200
    lines = gw.access_log(until=lambda l: len(l) >= 2)
    assert [x.get("auth_reason") for x in lines if x["status"] == 401] == ["missing"]


def test_required_mode_ends_the_handshake_without_a_certificate(start_gateway, echo, port, pki):
    server_ca, server, clients = pki
    partner = clients.issue_client("partner", ["spiffe://acme/orders"])
    gw = start_gateway(mtls_config(port, echo().address, server, clients.ca_file, mode="required",
                                   mappings=[mapping(san_uri="spiffe://acme/orders")]))
    with pytest.raises(TLS_FAILURES), client(server_ca) as c:
        get(c, gw, "/open/x")
    with client(server_ca, partner) as c:
        assert get(c, gw).status_code == 200


def test_certificates_the_handshake_refuses_never_reach_the_route(start_gateway, echo, port, pki, tmp_path):
    server_ca, server, clients = pki
    other = TestCa(tmp_path, "other client CA")
    now = dt.datetime.now(dt.timezone.utc)
    bad = {
        "wrong_ca": other.issue_client("wrong-ca", ["spiffe://acme/orders"]),
        "expired": clients.issue_client("expired", ["spiffe://acme/orders"],
                                        not_before=now - dt.timedelta(days=2), not_after=now - dt.timedelta(days=1)),
        "not_yet_valid": clients.issue_client("future", ["spiffe://acme/orders"],
                                              not_before=now + dt.timedelta(days=1), not_after=now + dt.timedelta(days=2)),
        "server_only_eku": clients.issue_client("server-eku", ["spiffe://acme/orders"], eku="server"),
    }
    good = clients.issue_client("good", ["spiffe://acme/orders"])
    gw = start_gateway(mtls_config(port, echo().address, server, clients.ca_file,
                                   mappings=[mapping(san_uri="spiffe://acme/orders")]))
    for name, issued in bad.items():
        with pytest.raises(TLS_FAILURES), client(server_ca, issued) as c:
            get(c, gw, "/open/x")
        assert name  # the failing case is named in a failure report
    with client(server_ca, good) as c:
        assert get(c, gw).status_code == 200
    # No bad certificate got as far as a request.
    assert all(x["status"] == 200 for x in gw.access_log())


def test_a_certificate_without_extended_key_usage_is_accepted(start_gateway, echo, port, pki):
    """RFC 5280: a certificate with no extended key usage is valid for every purpose, and OpenSSL
    follows it. Pinned here so a change of that default is a deliberate one (a known limitation, see OPERATIONS)."""
    server_ca, server, clients = pki
    plain = clients.issue_client("no-eku", ["spiffe://acme/orders"], eku=None)
    gw = start_gateway(mtls_config(port, echo().address, server, clients.ca_file,
                                   mappings=[mapping(san_uri="spiffe://acme/orders")]))
    with client(server_ca, plain) as c:
        assert get(c, gw).status_code == 200


def test_a_verified_certificate_that_no_row_names_is_unmapped_and_two_consumers_are_ambiguous(start_gateway, echo, port, pki):
    server_ca, server, clients = pki
    stranger = clients.issue_client("stranger", ["spiffe://acme/other"])
    both = clients.issue_client("both", ["spiffe://acme/orders"], dns=["billing.acme.test"])
    gw = start_gateway(mtls_config(port, echo().address, server, clients.ca_file, mappings=[
        mapping(san_uri="spiffe://acme/orders"),
        mapping(san_dns="billing.acme.test", consumer="billing"),
    ]))
    with client(server_ca, stranger) as c:
        assert get(c, gw).status_code == 401
    with client(server_ca, both) as c:
        assert get(c, gw).status_code == 401
    lines = gw.access_log(until=lambda l: len(l) >= 2)
    assert sorted(x["auth_reason"] for x in lines) == ["ambiguous", "unmapped"]
    text = gw.metrics()
    assert 'gatewayd_auth_rejections_total{route="api",reason="unmapped"} 1' in text
    assert 'gatewayd_auth_rejections_total{route="api",reason="ambiguous"} 1' in text


def test_a_mapped_consumer_without_the_scope_is_403_not_401(start_gateway, echo, port, pki):
    server_ca, server, clients = pki
    viewer = clients.issue_client("viewer", ["spiffe://acme/viewer"])
    # One row has the scope, so the rule can match at all; the viewer's row has none.
    gw = start_gateway(mtls_config(port, echo().address, server, clients.ca_file, mappings=[
        mapping(san_uri="spiffe://acme/orders"),
        mapping(san_uri="spiffe://acme/viewer", consumer="viewer", scopes=[])]))
    with client(server_ca, viewer) as c:
        r = get(c, gw)
    assert r.status_code == 403 and r.json()["code"] == "forbidden"


def test_the_chain_depth_counts_intermediate_certificates(start_gateway, echo, port, pki, tmp_path):
    server_ca, server, clients = pki
    one = clients.intermediate("client intermediate one")
    two = one.intermediate("client intermediate two")
    shallow = one.issue_client("shallow", ["spiffe://acme/orders"])
    deep = two.issue_client("deep", ["spiffe://acme/orders"])
    gw = start_gateway(mtls_config(port, echo().address, server, clients.ca_file, depth=1,
                                   mappings=[mapping(san_uri="spiffe://acme/orders")]))
    with client(server_ca, shallow) as c:
        assert get(c, gw).status_code == 200
    with pytest.raises(TLS_FAILURES), client(server_ca, deep) as c:
        get(c, gw)


def test_expiry_and_revocation_are_checked_on_every_request_of_a_live_connection(start_gateway, echo, port, pki):
    server_ca, server, clients = pki
    revoked = clients.issue_client("revoked", ["spiffe://acme/revoked"])
    rows = [mapping(san_uri="spiffe://acme/short", consumer="short"), mapping(san_uri="spiffe://acme/revoked", consumer="doomed")]
    config = mtls_config(port, echo().address, server, clients.ca_file, mappings=rows)
    gw = start_gateway(config)
    # Issued once the gateway is up, so its few seconds of life do not include the start.
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    short = clients.issue_client("short", ["spiffe://acme/short"], not_after=now + dt.timedelta(seconds=4))
    with client(server_ca, short) as c_short, client(server_ca, revoked) as c_revoked:
        assert get(c_short, gw).status_code == 200
        assert get(c_revoked, gw).status_code == 200
        # The deny list changes with a reload; the open connection is not touched, the next request is.
        config["spec"]["policies"][0]["revoked"] = [{"cert_sha256": revoked.cert_sha256}]
        gw.write_config(config)
        assert gw.admin("POST", "/v1/reload")[0] == 200
        assert get(c_revoked, gw).status_code == 401
        # Expiry passes on the open connection.
        time.sleep(max(0.0, (now + dt.timedelta(seconds=5) - dt.datetime.now(dt.timezone.utc)).total_seconds()))
        assert get(c_short, gw).status_code == 401
    lines = gw.access_log(until=lambda l: {x.get("auth_reason") for x in l} >= {"revoked", "expired"})
    assert {x.get("auth_reason") for x in lines} >= {"revoked", "expired"}
    # A new handshake with the expired certificate does not even start a request.
    with pytest.raises(TLS_FAILURES), client(server_ca, short) as c:
        get(c, gw)


def test_a_key_revocation_refuses_a_renewed_certificate_of_the_same_key_and_no_other(start_gateway, echo, port, pki):
    server_ca, server, clients = pki
    partner = clients.issue_client("partner", ["spiffe://acme/orders"])
    renewed = clients.issue_client("partner-renewed", ["spiffe://acme/orders"], same_key_as=partner)
    rekeyed = clients.issue_client("partner-rekeyed", ["spiffe://acme/orders"])
    assert renewed.spki_sha256 == partner.spki_sha256 and renewed.cert_sha256 != partner.cert_sha256
    assert rekeyed.spki_sha256 != partner.spki_sha256
    config = mtls_config(port, echo().address, server, clients.ca_file,
                         mappings=[mapping(san_uri="spiffe://acme/orders")],
                         revoked=[{"spki_sha256": partner.spki_sha256}])
    gw = start_gateway(config)
    with client(server_ca, partner) as c:
        assert get(c, gw).status_code == 401
    with client(server_ca, renewed) as c:
        assert get(c, gw).status_code == 401
    with client(server_ca, rekeyed) as c:
        assert get(c, gw).status_code == 200
    lines = gw.access_log(until=lambda l: len(l) >= 3)
    assert [x.get("auth_reason") for x in lines if x["status"] == 401] == ["revoked", "revoked"]


def test_the_trust_bundle_changes_without_a_restart_and_a_removed_ca_ends_live_connections(start_gateway, echo, port, pki, tmp_path):
    server_ca, server, clients = pki
    rotated = TestCa(tmp_path, "rotated client CA")
    old = clients.issue_client("old", ["spiffe://acme/orders"])
    new = rotated.issue_client("new", ["spiffe://acme/orders"])
    ca_file = tmp_path / "clients.pem"
    bundle(ca_file, clients)
    config = mtls_config(port, echo().address, server, ca_file, mappings=[mapping(san_uri="spiffe://acme/orders")])
    gw = start_gateway(config)

    def reload() -> None:
        status, body = gw.admin("POST", "/v1/reload")
        assert status == 200, body

    with client(server_ca, old) as live:
        assert get(live, gw).status_code == 200
        with pytest.raises(TLS_FAILURES), client(server_ca, new) as c:
            get(c, gw)
        # The overlap of a rotation: both CAs. The live connection is undisturbed, the new client is let in.
        bundle(ca_file, clients, rotated)
        reload()
        assert get(live, gw).status_code == 200
        with client(server_ca, new) as c:
            assert get(c, gw).status_code == 200
        # The old CA leaves: the connection verified under it is refused at its next request, and its client at the next handshake.
        bundle(ca_file, rotated)
        reload()
        assert get(live, gw).status_code == 401
    assert gw.access_log(until=lambda l: any(x.get("auth_reason") == "untrusted" for x in l))
    with pytest.raises(TLS_FAILURES), client(server_ca, old) as c:
        get(c, gw)
    with client(server_ca, new) as c:
        assert get(c, gw).status_code == 200
    # The same bundle read again changes nothing for a connection that is open.
    with client(server_ca, new) as live:
        assert get(live, gw).status_code == 200
        reload()
        assert get(live, gw).status_code == 200


def test_a_connection_verified_under_a_removed_ca_has_no_standing_on_a_route_that_binds_no_policy(start_gateway, echo, port, pki, tmp_path):
    """The standing of the connection is checked for every request, not only on routes that bind a
    `client_cert` policy: `/open` binds nothing, and still refuses once the CA is gone. The
    refusal is a gateway error response, so the connection is closed and the client cannot use it again."""
    server_ca, server, clients = pki
    rotated = TestCa(tmp_path, "rotated client CA")
    old = clients.issue_client("old", ["spiffe://acme/orders"])
    ca_file = tmp_path / "clients.pem"
    bundle(ca_file, clients, rotated)
    gw = start_gateway(mtls_config(port, echo().address, server, ca_file, mappings=[mapping(san_uri="spiffe://acme/orders")]))
    with client(server_ca, old) as live:
        assert get(live, gw, "/open/x").status_code == 200
        bundle(ca_file, rotated)
        status, body = gw.admin("POST", "/v1/reload")
        assert status == 200, body
        refused = get(live, gw, "/open/x")
        assert refused.status_code == 401
        assert refused.json()["code"] == "unauthorized"
        # A new handshake with the same certificate does not even start a request.
        with pytest.raises(TLS_FAILURES):
            get(live, gw, "/open/x")
    lines = gw.access_log(until=lambda l: any(x.get("auth_reason") == "untrusted" for x in l))
    assert [x["path"] for x in lines if x.get("auth_reason") == "untrusted"] == ["/open/x"]


def test_a_bundle_that_cannot_be_read_refuses_the_reload_and_keeps_the_old_one(start_gateway, echo, port, pki, tmp_path):
    server_ca, server, clients = pki
    partner = clients.issue_client("partner", ["spiffe://acme/orders"])
    ca_file = tmp_path / "clients.pem"
    bundle(ca_file, clients)
    gw = start_gateway(mtls_config(port, echo().address, server, ca_file, mappings=[mapping(san_uri="spiffe://acme/orders")]))
    ca_file.write_bytes(b"not a certificate")
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 422 and body["errors"][0]["pointer"] == "/spec/listeners/0/client_auth/ca_file"
    assert "not a certificate" not in json.dumps(body)
    with client(server_ca, partner) as c:
        assert get(c, gw).status_code == 200


def test_mode_and_depth_need_a_restart(start_gateway, echo, port, pki):
    server_ca, server, clients = pki
    config = mtls_config(port, echo().address, server, clients.ca_file, mappings=[mapping(san_uri="spiffe://acme/orders")])
    gw = start_gateway(config)
    for change in ({"mode": "required"}, {"max_chain_depth": 5}):
        changed = json.loads(json.dumps(config))
        changed["spec"]["listeners"][0]["client_auth"].update(change)
        gw.write_config(changed)
        status, problem = gw.admin("POST", "/v1/reload")
        assert status == 409 and problem["code"] == "RESTART_REQUIRED", change
        assert problem["errors"][0]["pointer"] == "/spec/listeners/0/client_auth"
    removed = json.loads(json.dumps(config))
    del removed["spec"]["listeners"][0]["client_auth"]
    removed["spec"]["policies"] = []
    removed["spec"]["routes"][0]["policy_ids"] = []
    gw.write_config(removed)
    assert gw.admin("POST", "/v1/reload")[1]["code"] == "RESTART_REQUIRED"


@pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1_3, ssl.TLSVersion.TLSv1_2])
def test_a_session_is_never_resumed_on_a_listener_with_client_auth(start_gateway, echo, port, pki, version):
    server_ca, server, clients = pki
    partner = clients.issue_client("partner", ["spiffe://acme/orders"])
    gw = start_gateway(mtls_config(port, echo().address, server, clients.ca_file, mappings=[mapping(san_uri="spiffe://acme/orders")]))
    context = ssl.create_default_context(cafile=str(server_ca.ca_file))
    context.load_cert_chain(str(partner.cert_file), str(partner.key_file))
    context.minimum_version = context.maximum_version = version

    def connect(session=None):
        raw = socket.create_connection(("127.0.0.1", gw.port), timeout=5)
        tls = context.wrap_socket(raw, server_hostname="api.localhost", session=session)
        tls.sendall(b"GET /api/x HTTP/1.1\r\nHost: api.localhost\r\nConnection: close\r\n\r\n")
        data = b""
        while chunk := tls.recv(65536):
            data += chunk
        assert data.startswith(b"HTTP/1.1 200")
        return tls

    first = connect()
    session, reused_first = first.session, first.session_reused
    first.close()
    second = connect(session)
    assert reused_first is False
    assert second.session_reused is False
    second.close()


def test_the_listener_reports_the_expiry_of_its_client_ca(start_gateway, echo, port, pki):
    server_ca, server, clients = pki
    gw = start_gateway(mtls_config(port, echo().address, server, clients.ca_file, mappings=[mapping(san_uri="spiffe://acme/orders")]))
    sample = [line for line in gw.metrics().splitlines() if line.startswith('gatewayd_listener_client_ca_not_after_seconds{listener="http"}')]
    assert len(sample) == 1
    not_after = clients.cert.not_valid_after_utc.timestamp()
    assert float(sample[0].split()[-1]) == pytest.approx(not_after, abs=1)


def test_a_ca_reference_is_refused_by_a_standalone_node(echo, port, pki, tmp_path):
    import subprocess

    server_ca, server, clients = pki
    config = mtls_config(port, echo().address, server, clients.ca_file, mappings=[mapping(san_uri="spiffe://acme/orders")])
    del config["spec"]["listeners"][0]["client_auth"]["ca_file"]
    config["spec"]["listeners"][0]["client_auth"]["ca_ref"] = "client-ca"
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    run = subprocess.run([str(gatewayd_bin()), "serve", "--config", str(path), "--output", "json"],
                         capture_output=True, timeout=20)
    assert run.returncode != 0
    assert b"CAPABILITY_UNAVAILABLE" in run.stderr + run.stdout
    assert b"/spec/listeners/0/client_auth/ca_ref" in run.stderr + run.stdout


def test_a_response_made_for_a_certificate_caller_is_never_cached(start_gateway, port, pki):
    """The cache key does not carry the caller, so a request that a certificate identified neither reads
    nor fills the cache (the bypass is counted as `authorization`, as for a bearer token)."""
    from cache_upstream import CacheUpstream

    server_ca, server, clients = pki
    partner = clients.issue_client("partner", ["spiffe://acme/orders"])
    up = CacheUpstream()
    try:
        config = mtls_config(port, up.address, server, clients.ca_file,
                             mappings=[mapping(san_uri="spiffe://acme/orders")])
        config["spec"]["policies"].append({"id": "cache", "kind": "response_cache"})
        config["spec"]["response_cache_store"] = {}
        config["spec"]["routes"][0]["policy_ids"].append("cache")
        gw = start_gateway(config)
        with client(server_ca, partner) as c:
            first, second = get(c, gw, "/api/item"), get(c, gw, "/api/item")
        assert (first.status_code, second.status_code) == (200, 200)
        assert "age" not in second.headers
        assert up.count("/api/item") == 2
        lines = gw.access_log(until=lambda l: sum(1 for e in l if e["path"] == "/api/item") >= 2)
        assert [e.get("cache_reason") for e in lines if e["path"] == "/api/item"] == ["authorization"] * 2
    finally:
        up.close()
