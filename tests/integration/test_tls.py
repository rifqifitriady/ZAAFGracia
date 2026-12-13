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
