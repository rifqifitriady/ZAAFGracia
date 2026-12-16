from __future__ import annotations

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from zaaf_console_managed.problems import PROBLEM_MEDIA_TYPE, Problem, install_problem_handlers, problem_response


def make_app() -> FastAPI:
    app = FastAPI()
    install_problem_handlers(app)

    @app.middleware("http")
    async def request_id(request, call_next):  # type: ignore[no-untyped-def]
        request.scope.setdefault("state", {})["request_id"] = "req-1"
        response = await call_next(request)
        response.headers["x-seen-code"] = str(request.scope["state"].get("problem_code", ""))
        return response

    @app.get("/boom")
    def boom() -> None:
        raise Problem(429, "console_busy", "Too many requests.", headers={"Retry-After": "3"}, reasons=["a"])

    @app.get("/items/{number}")
    def item(number: int) -> dict[str, int]:
        return {"number": number}

    return app


def test_problem_body_shape_headers_and_state() -> None:
    response = TestClient(make_app()).get("/boom")
    assert response.status_code == 429
    assert response.headers["content-type"] == PROBLEM_MEDIA_TYPE
    assert response.headers["retry-after"] == "3"
    assert response.headers["x-seen-code"] == "console_busy"
    assert response.json() == {
        "type": "about:blank", "title": "Too many requests.", "status": 429, "code": "console_busy",
        "request_id": "req-1", "reasons": ["a"],
    }


def test_validation_errors_are_400_request_invalid_and_never_echo_the_input() -> None:
    response = TestClient(make_app()).get("/items/SECRET-VALUE")
    assert response.status_code == 400
    assert response.headers["content-type"] == PROBLEM_MEDIA_TYPE
    body = response.json()
    assert (body["code"], body["status"], body["request_id"]) == ("request_invalid", 400, "req-1")
    assert "SECRET-VALUE" not in response.text and set(body) == {"type", "title", "status", "code", "request_id"}


def test_unknown_path_and_wrong_method_are_problems() -> None:
    client = TestClient(make_app())
    missing = client.get("/nope")
    assert (missing.status_code, missing.json()["code"], missing.headers["content-type"]) == (404, "not_found", PROBLEM_MEDIA_TYPE)
    wrong = client.post("/items/1")
    assert (wrong.status_code, wrong.json()["code"]) == (405, "method_not_allowed")
    assert "allow" in wrong.headers


def test_problem_response_without_a_request_id_and_extras_cannot_hide_the_code() -> None:
    state: dict[str, object] = {}
    response = problem_response(state, Problem(503, "idp_unavailable", "The identity provider is unavailable."))
    assert state["problem_code"] == "idp_unavailable"
    assert json.loads(response.body)["request_id"] == ""
