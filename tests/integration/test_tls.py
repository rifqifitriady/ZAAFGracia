"""HTTPS listeners and upstream TLS (spec section 3.1, 3.2 and 3.5)."""

from __future__ import annotations

import json
import socket
import ssl
import subprocess

import httpx
import pytest

from conftest import backend, gatewayd_bin, make_config
from pki import TestCa

HOST = {"host": "api.localhost"}


def listener_tls(issued) -> dict:
    return {"certificate_file": str(issued.cert_file), "private_key_file": str(issued.key_file)}


def https_client(ca: TestCa, *, http2: bool = False) -> httpx.Client:
    context = ssl.create_default_context(cafile=str(ca.ca_file))
    return httpx.Client(verify=context, http2=http2, timeout=10)


@pytest.mark.parametrize("http2", [False, True])
def test_https_listener_serves_http1_and_negotiates_h2_only_when_enabled(start_gateway, echo, ca, port, http2):
    server = ca.issue("gateway", ["api.localhost", "127.0.0.1"])
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], http2=http2, tls=listener_tls(server)))
    assert gw.url.startswith("https://")
    with https_client(ca) as c:
        r = c.get(f"{gw.url}/api/h1", headers=HOST)
    assert r.status_code == 200 and r.http_version == "HTTP/1.1"
    assert r.json()["path"] == "/api/h1"
    with https_client(ca, http2=True) as c:
        r = c.get(f"{gw.url}/api/h2", headers=HOST)
    assert r.status_code == 200
    assert r.http_version == ("HTTP/2" if http2 else "HTTP/1.1")


def test_https_listener_presents_the_configured_certificate(start_gateway, echo, ca, port):
    server = ca.issue("gateway", ["api.localhost", "127.0.0.1"])
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], tls=listener_tls(server)))
    context = ssl.create_default_context(cafile=str(ca.ca_file))
    with socket.create_connection(("127.0.0.1", gw.port), timeout=5) as raw:
        with context.wrap_socket(raw, server_hostname="api.localhost") as tls:
            der = tls.getpeercert(binary_form=True)
    assert ssl.DER_cert_to_PEM_cert(der).strip() == server.cert_file.read_text().strip()


def run_serve(config: dict, tmp_path) -> subprocess.CompletedProcess:
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    return subprocess.run(
        [str(gatewayd_bin()), "serve", "--config", str(path), "--output", "json"],
        capture_output=True,
        timeout=20,
    )


def port_is_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


@pytest.mark.parametrize(
    "case, pointer, message",
    [
        ("expired", "/spec/listeners/0/tls/certificate_file", "certificate has expired"),
        ("mismatched", "/spec/listeners/0/tls/private_key_file", "private key does not match the certificate"),
    ],
)
def test_unusable_listener_certificate_exits_1_before_binding(echo, ca, tmp_path, port, case, pointer, message):
    if case == "expired":
        issued = ca.issue("gateway", ["api.localhost"], expired=True)
        tls = listener_tls(issued)
    else:
        issued = ca.issue("gateway", ["api.localhost"])
        tls = {"certificate_file": str(issued.cert_file), "private_key_file": str(ca.other_key("other"))}
    up = echo()
    result = run_serve(make_config(port, [backend("echo", up.address)], tls=tls), tmp_path)
    assert result.returncode == 1, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert error == {"code": "TLS_INVALID", "pointer": pointer, "message": message}
    assert b'"event":"starting"' not in result.stderr
    assert port_is_free(port)


def upstream_tls(server_name: str, ca_file=None) -> dict:
    tls = {"enabled": True, "server_name": server_name}
    if ca_file:
        tls["ca_file"] = str(ca_file)
    return tls


def test_upstream_tls_with_custom_ca_and_http1_alpn(start_gateway, echo, ca, port):
    cert = ca.issue("upstream", ["echo.upstream.test"])
    up = echo(tls=(cert.cert_file, cert.key_file))
    gw = start_gateway(
        make_config(port, [backend("echo", up.address, tls=upstream_tls("echo.upstream.test", ca.ca_file))])
    )
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{gw.url}/api/secure", headers=HOST)
    assert r.status_code == 200
    seen = r.json()
    assert seen["path"] == "/api/secure"
    # The upstream offers h2 and http/1.1; an HTTP1 backend must only offer http/1.1.
    assert seen["alpn"] == "http/1.1"


def test_upstream_hostname_mismatch_is_502_upstream_tls(start_gateway, echo, ca, port):
    cert = ca.issue("upstream", ["echo.upstream.test"])
    up = echo(tls=(cert.cert_file, cert.key_file))
    gw = start_gateway(
        make_config(port, [backend("echo", up.address, tls=upstream_tls("other.upstream.test", ca.ca_file))])
    )
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_tls"
    entries = gw.access_log(until=lambda lines: any(line["error"] == "upstream_tls" for line in lines))
    assert entries[-1]["error"] == "upstream_tls"


def test_upstream_signed_by_an_untrusted_ca_is_502_upstream_tls(start_gateway, echo, ca, tmp_path, port):
    cert = ca.issue("upstream", ["echo.upstream.test"])
    up = echo(tls=(cert.cert_file, cert.key_file))
    other = TestCa(tmp_path, name="Other CA")
    gw = start_gateway(
        make_config(port, [backend("echo", up.address, tls=upstream_tls("echo.upstream.test", other.ca_file))])
    )
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_tls"


def test_upstream_private_ca_is_untrusted_without_ca_file(start_gateway, echo, ca, port):
    """Without `ca_file` the system trust store applies, which does not know the test CA."""
    cert = ca.issue("upstream", ["echo.upstream.test"])
    up = echo(tls=(cert.cert_file, cert.key_file))
    gw = start_gateway(make_config(port, [backend("echo", up.address, tls=upstream_tls("echo.upstream.test"))]))
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_tls"


def test_pooled_upstream_connections_are_not_shared_across_trust_roots(start_gateway, echo, ca, tmp_path, port):
    """Two backends with the same address and SNI but different `ca_file` must not
    reuse each other's verified keep-alive connections."""
    cert = ca.issue("upstream", ["echo.upstream.test"])
    up = echo(tls=(cert.cert_file, cert.key_file))
    other = TestCa(tmp_path, name="Other CA")
    config = make_config(
        port,
        [
            backend("trusted", up.address, tls=upstream_tls("echo.upstream.test", ca.ca_file)),
            backend("untrusting", up.address, tls=upstream_tls("echo.upstream.test", other.ca_file)),
        ],
    )
    route = config["spec"]["routes"][0]
    second = json.loads(json.dumps(route))
    second["id"] = "other"
    second["matches"][0]["path"]["value"] = "/other"
    second["action"]["backend_refs"] = [{"backend_id": "untrusting", "weight": 1}]
    config["spec"]["routes"].append(second)
    gw = start_gateway(config)
    with httpx.Client(timeout=10) as c:
        # Warm the pool: the trusted backend leaves a verified keep-alive connection.
        for _ in range(2):
            assert c.get(f"{gw.url}/api/x", headers=HOST).status_code == 200
        r = c.get(f"{gw.url}/other/x", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_tls"
