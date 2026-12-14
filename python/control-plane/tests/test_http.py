"""HTTP rules, health and authentication at the edge of the app (spec §2, §3, §8)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator

import psycopg
import pytest
from psycopg import sql
from conftest import FakeIssuer, PgServer
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict

from gateway_control.store import sets as sets_store


def test_live_and_ready(client: TestClient) -> None:
    assert client.get("/health/live").json() == {"status": "live"}
    ready = client.get("/health/ready")
    assert (ready.status_code, ready.json()) == (200, {"status": "ready"})


def test_every_response_carries_the_request_id_and_security_headers(client: TestClient) -> None:
    responses = [
        client.get("/health/live", headers={"X-Request-ID": "chosen-by-client"}),
        client.get("/api/v1/me"),
        client.get("/nowhere"),
        client.options("/api/v1/me"),
    ]
    ids = set()
    for response in responses:
        request_id = response.headers["X-Request-ID"]
        assert str(uuid.UUID(request_id)) == request_id and uuid.UUID(request_id).version == 4
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert "set-cookie" not in response.headers
        assert "access-control-allow-origin" not in response.headers
        ids.add(request_id)
    assert len(ids) == 4


def test_problems_carry_code_and_request_id(client: TestClient) -> None:
    response = client.get("/nowhere")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body == {"type": "about:blank", "title": "Not found.", "status": 404, "code": "not_found",
                    "request_id": response.headers["X-Request-ID"]}


def test_options_is_405(client: TestClient) -> None:
    response = client.options("/api/v1/deployment-sets")
    assert (response.status_code, response.json()["code"]) == (405, "method_not_allowed")


def test_a_large_content_length_is_refused_before_reading(client: TestClient) -> None:
    response = client.post("/api/v1/deployment-sets", content=b"x" * (4_194_304 + 1), headers={"Content-Type": "application/json"})
    assert (response.status_code, response.json()["code"]) == (413, "payload_too_large")


def test_a_missing_token_needs_authentication(client: TestClient) -> None:
    response = client.get("/api/v1/me")
    assert response.status_code == 401
    assert response.json()["code"] == "authentication_required"
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_an_invalid_token_is_401_and_the_reason_is_only_logged(client: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    response = client.get("/api/v1/me", headers={"Authorization": "Bearer not.a.jwt"})
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_token"
    assert "malformed" not in response.text
    assert response.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
    err = capsys.readouterr().err
    assert '"event":"token_rejected"' in err and '"reason":"malformed"' in err
    assert "not.a.jwt" not in err


def test_the_request_log_is_one_json_line_per_request(client: TestClient, token_for: Callable[..., dict[str, str]], capsys: pytest.CaptureFixture[str]) -> None:
    capsys.readouterr()
    response = client.get("/api/v1/me", headers=token_for("alice", "gc-viewers"))
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if '"event":"request"' in line]
    assert len(lines) == 1
    assert lines[0]["route"] == "/api/v1/me" and lines[0]["status"] == 200 and lines[0]["actor"] == "alice"
    assert lines[0]["request_id"] == response.headers["X-Request-ID"]
    assert set(lines[0]) <= {"ts", "level", "event", "request_id", "method", "route", "status", "duration_ms", "actor", "set_id", "code"}


def test_idp_down_at_startup(make_client: Callable[..., TestClient], issuer: FakeIssuer, token_for: Callable[..., dict[str, str]]) -> None:
    issuer.available = False
    client = make_client()
    ready = client.get("/health/ready")
    assert (ready.status_code, ready.json()) == (503, {"status": "not_ready", "reasons": ["idp_unavailable"]})
    me = client.get("/api/v1/me", headers=token_for("alice", "gc-viewers"))
    assert (me.status_code, me.json()["code"]) == (503, "idp_unavailable")


def test_database_down_makes_ready_fail(client: TestClient, pg: PgServer, database: str) -> None:
    with psycopg.connect(pg.admin_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(conninfo_to_dict(database)["dbname"])))
    ready = client.get("/health/ready")
    assert ready.status_code == 503
    assert "database_unavailable" in ready.json()["reasons"]


def test_me_reports_identity_and_roles(client: TestClient, token_for: Callable[..., dict[str, str]], issuer: FakeIssuer) -> None:
    body = client.get("/api/v1/me", headers=token_for("alice", "gc-editors", "unmapped")).json()
    assert body == {"issuer": issuer.issuer, "subject": "alice", "global_role": "editor", "set_roles": []}


def test_a_streamed_body_past_4_mib_is_cut(client: TestClient, token_for: Callable[..., dict[str, str]]) -> None:
    def chunks() -> Iterator[bytes]:
        for _ in range(5):
            yield b"x" * 1_000_000

    response = client.post("/api/v1/deployment-sets", content=chunks(), headers={**token_for("root", "gc-admins"), "Content-Type": "application/json"})
    assert (response.status_code, response.json()["code"]) == (413, "payload_too_large")


def test_an_unhandled_exception_is_a_generic_500(
    make_client: Callable[..., TestClient], token_for: Callable[..., dict[str, str]], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def explode(conn: object) -> None:
        raise RuntimeError("canary-secret")

    monkeypatch.setattr(sets_store, "all_sets", explode)
    client = make_client(raise_server_exceptions=False)
    response = client.get("/api/v1/me", headers=token_for("alice", "gc-viewers"))
    assert (response.status_code, response.json()["code"], response.json()["title"]) == (500, "internal", "Internal server error.")
    assert response.headers["Cache-Control"] == "no-store" and response.headers["X-Content-Type-Options"] == "nosniff"
    assert "canary-secret" not in response.text and "canary-secret" not in capsys.readouterr().err
