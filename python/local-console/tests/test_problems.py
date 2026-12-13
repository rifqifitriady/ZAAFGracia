from __future__ import annotations

from conftest import BASE_URL, CSRF
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field


class Odd(BaseModel):
    model_config = ConfigDict(populate_by_name=False)
    odd: str = Field(alias="a/b~c")


def test_405_carries_the_allow_header(make_client) -> None:
    response = make_client().post("/api/auth/session", headers=CSRF)
    assert response.status_code == 405
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "method_not_allowed"
    assert "GET" in response.headers["allow"]


def test_unexpected_errors_are_a_generic_500_problem(make_client) -> None:
    app = make_client().app

    @app.post("/api/boom")  # a GET added now would sit behind the console's catch-all route
    def boom() -> None:
        raise RuntimeError("secret detail /etc/passwd")

    response = TestClient(app, base_url=BASE_URL, raise_server_exceptions=False).post("/api/boom", headers=CSRF)
    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["code"] == "internal_error"
    assert "secret" not in response.text and "passwd" not in response.text


def test_error_pointers_are_rfc_6901_escaped_and_json_errors_have_an_empty_pointer(make_client) -> None:
    app = make_client().app

    @app.post("/api/odd")
    def odd(body: Odd) -> None:
        return None

    client = TestClient(app, base_url=BASE_URL)
    missing = client.post("/api/odd", json={}, headers=CSRF)
    assert missing.status_code == 400
    assert missing.json()["errors"][0]["pointer"] == "/a~1b~0c"
    broken = client.post("/api/odd", content=b"{not json", headers={**CSRF, "Content-Type": "application/json"})
    assert broken.status_code == 400
    assert broken.json()["errors"][0]["pointer"] == ""
