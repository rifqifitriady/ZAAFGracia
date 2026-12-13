from __future__ import annotations

from conftest import BASE_URL, CSRF, sign_in, sign_in_and_change_password
from fastapi.testclient import TestClient


def test_other_host_headers_are_refused(make_client) -> None:
    client = make_client()
    for host in ("evil.example:8090", "127.0.0.1:9999", "localhost"):
        response = client.get("/api/auth/session", headers={"Host": host})
        assert response.status_code == 403
        assert response.json()["code"] == "forbidden_host"


def test_localhost_host_is_accepted(make_client) -> None:
    client = make_client()
    localhost = TestClient(client.app, base_url="http://localhost:8090")
    assert localhost.get("/api/auth/session").json()["code"] == "unauthenticated"


def test_foreign_origin_is_refused(make_client) -> None:
    client = make_client()
    foreign = TestClient(client.app, base_url=BASE_URL, headers={"Origin": "http://evil.example"})
    response = sign_in(foreign)
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden_origin"


def test_same_origin_is_accepted(make_client) -> None:
    client = make_client()
    response = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "admin123"},
        headers={**CSRF, "Origin": BASE_URL},
    )
    assert response.status_code == 200


def test_mutating_api_requests_need_the_console_header(make_client) -> None:
    client = make_client()
    sign_in_and_change_password(client)
    for method, path in [("POST", "/api/auth/login"), ("PUT", "/api/console/draft"), ("POST", "/api/console/validate")]:
        response = client.request(method, path, headers={"X-ZAAF-Console": "0"})
        assert response.status_code == 403
        assert response.json()["code"] == "csrf_header_missing"


def test_security_headers(make_client) -> None:
    response = make_client().get("/api/auth/session")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_csrf_header_absent_is_refused(make_client) -> None:
    client = make_client()
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 403
    assert response.json()["code"] == "csrf_header_missing"


def test_origin_null_is_refused(make_client) -> None:
    client = make_client()
    response = client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}, headers={**CSRF, "Origin": "null"}
    )
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden_origin"


def test_ipv6_and_trailing_dot_hosts_are_refused(make_client) -> None:
    client = make_client()
    for host in ("[::1]:8090", "127.0.0.1.:8090", "localhost.:8090"):
        response = client.get("/api/auth/session", headers={"Host": host})
        assert response.status_code == 403
        assert response.json()["code"] == "forbidden_host"


def test_early_refusals_carry_the_security_headers(make_client) -> None:
    client = make_client()
    refusals = [
        client.get("/api/auth/session", headers={"Host": "evil.example:8090"}),
        client.get("/api/auth/session", headers={"Origin": "http://evil.example"}),
        client.post("/api/auth/login", json={}),
    ]
    for response in refusals:
        assert response.status_code == 403
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["cache-control"] == "no-store"
