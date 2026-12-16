from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import CSRF, EXAMPLE_CONFIG, sign_in, sign_in_and_change_password

from zaaf_console.gatewayd import GatewaydRunner

EXAMPLE = json.loads(EXAMPLE_CONFIG.read_text())


@pytest.fixture
def client(make_client):
    client = make_client()
    sign_in_and_change_password(client)
    return client


def put_draft(client, document: dict, version: int | str | None):
    headers = dict(CSRF)
    if version is not None:
        headers["If-Match"] = f'"{version}"' if isinstance(version, int) else version
    return client.put("/api/console/draft", content=json.dumps(document), headers=headers)


def broken_example() -> dict:
    document = copy.deepcopy(EXAMPLE)
    document["spec"]["routes"][0]["matches"][0]["path"]["value"] = "/api?x"
    return document


def test_console_requires_a_session(make_client) -> None:
    client = make_client()
    for path in ("/api/console/context", "/api/console/draft", "/api/console/diff"):
        response = client.get(path)
        assert response.status_code == 401
        assert response.json()["code"] == "unauthenticated"


def test_default_password_only_allows_session_password_and_logout(make_client) -> None:
    client = make_client()
    sign_in(client)
    assert client.get("/api/auth/session").status_code == 200
    for method, path in [
        ("GET", "/api/console/context"),
        ("GET", "/api/console/draft"),
        ("POST", "/api/console/validate"),
        ("GET", "/api/console/diff"),
    ]:
        response = client.request(method, path, headers=CSRF)
        assert response.status_code == 403
        assert response.json()["code"] == "password_change_required"


def test_reset_password_locks_the_console_again(client, tmp_path) -> None:
    from zaaf_console.auth_store import AuthStore

    AuthStore(tmp_path / "state" / "auth.json").reset()
    assert client.get("/api/console/context").json()["code"] == "password_change_required"


def test_context(client) -> None:
    assert client.get("/api/console/context").json() == {
        "mode": "local",
        "source": "file",
        "runtime_connected": False,
        "capabilities": {"validate": True, "explain": True, "apply": {"enabled": False, "reason": "not_configured"}},
        "user": "admin",
    }


def test_draft_starts_as_the_base_with_version_1(client) -> None:
    response = client.get("/api/console/draft")
    assert response.headers["etag"] == '"1"'
    assert response.json() == {"version": 1, "draft": EXAMPLE, "base": EXAMPLE}
    assert response.headers["cache-control"] == "no-store"


def test_put_requires_if_match(client) -> None:
    response = put_draft(client, EXAMPLE, None)
    assert response.status_code == 428
    assert response.json()["code"] == "precondition_required"


def test_put_with_current_version_saves_and_returns_the_new_etag(client) -> None:
    changed = broken_example()
    response = put_draft(client, changed, 1)
    assert response.status_code == 200
    assert response.json() == {"version": 2}
    assert response.headers["etag"] == '"2"'
    assert client.get("/api/console/draft").json()["draft"] == changed


@pytest.mark.parametrize("stale", [1, '"one"', "*", 'W/"2"'])
def test_put_with_stale_or_unusable_if_match_is_412(client, stale) -> None:
    put_draft(client, EXAMPLE, 1)
    response = put_draft(client, EXAMPLE, stale)
    assert response.status_code == 412
    assert response.json()["code"] == "version_conflict"
    assert response.json()["current_version"] == 2


@pytest.mark.parametrize("sloppy", ['"01"', '"001"', '"+1"', '"1",', '" 1"'])
def test_put_if_match_must_be_the_exact_etag_the_server_issued(client, sloppy: str) -> None:
    response = put_draft(client, broken_example(), sloppy)  # the current version is 1
    assert response.status_code == 412
    assert response.json()["code"] == "version_conflict"
    assert client.get("/api/console/draft").json()["version"] == 1


def test_put_rejects_bodies_over_4_mib(client) -> None:
    big = {"padding": "x" * (4 * 1024 * 1024)}
    response = put_draft(client, big, 1)
    assert response.status_code == 413
    assert response.json()["code"] == "draft_too_large"
    assert client.get("/api/console/draft").json()["version"] == 1


@pytest.mark.parametrize("body", [b"{nope", b"[1]", b"\xff"])
def test_put_rejects_non_object_json(client, body: bytes) -> None:
    response = client.put("/api/console/draft", content=body, headers={**CSRF, "If-Match": '"1"'})
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_draft"


def test_validate_valid_draft(client) -> None:
    assert client.post("/api/console/validate", headers=CSRF).json() == {"version": 1, "valid": True, "errors": []}


def test_validate_returns_rust_errors_for_the_current_version(client) -> None:
    put_draft(client, broken_example(), 1)
    body = client.post("/api/console/validate", headers=CSRF).json()
    assert body["version"] == 2
    assert body["valid"] is False
    assert body["errors"][0]["code"] == "INVALID_MATCH"
    assert body["errors"][0]["pointer"] == "/spec/routes/0/matches/0/path/value"


def test_explain_shows_the_matching_route(client) -> None:
    response = client.post(
        "/api/console/explain",
        json={"host": "api.localhost", "method": "GET", "path": "/api/orders", "headers": []},
        headers=CSRF,
    )
    body = response.json()
    assert response.status_code == 200
    assert body["version"] == 1
    assert body["matched"] is True
    assert body["route_id"] == "echo-route"
    assert body["listener_id"] == "http"
    assert body["policy_ids"] == ["ip-limit"]
    assert body["action"]["backend_refs"] == [{"backend_id": "echo", "weight": 1}]


CORS = {
    "id": "web-app", "kind": "cors", "allow_origins": ["https://app.example.com"],
    "allow_methods": ["GET", "POST"], "allow_headers": ["content-type"],
}  # fmt: skip


def with_cors() -> dict:
    document = copy.deepcopy(EXAMPLE)
    document["spec"]["policies"].append(CORS)
    document["spec"]["routes"][0]["policy_ids"].append("web-app")
    return document


def explain_preflight(client, origin: str, request_headers: str) -> dict:
    headers = [
        {"name": "Origin", "value": origin},
        {"name": "Access-Control-Request-Method", "value": "POST"},
        {"name": "Access-Control-Request-Headers", "value": request_headers},
    ]
    response = client.post(
        "/api/console/explain",
        json={"host": "api.localhost", "method": "OPTIONS", "path": "/api/orders", "headers": headers},
        headers=CSRF,
    )
    assert response.status_code == 200
    return response.json()


def test_explain_passes_the_cors_preflight_through(client) -> None:
    put_draft(client, with_cors(), 1)
    allowed = explain_preflight(client, "https://app.example.com", "Content-Type")
    assert allowed["version"] == 2 and allowed["matched"] is True
    assert allowed["route_id"] == "echo-route"
    assert allowed["cors_preflight"] == {"policy_id": "web-app", "status": 204, "reason": None}
    denied = explain_preflight(client, "https://app.example.com", "x-other")
    assert denied["cors_preflight"] == {"policy_id": "web-app", "status": 403, "reason": "headers_not_allowed"}
    # Not a preflight: the key is absent.
    plain = client.post(
        "/api/console/explain", json={"host": "api.localhost", "method": "GET", "path": "/api/orders"}, headers=CSRF
    ).json()
    assert "cors_preflight" not in plain


FILTERS = [
    {"type": "url_rewrite", "hostname": "orders.internal", "path": {"type": "replace_prefix_match", "value": "/orders"}},
    {"type": "request_header_modifier", "set": [{"name": "x-api-version", "value": "1"}], "remove": ["x-debug"]},
    {"type": "response_header_modifier", "add": [{"name": "cache-control", "value": "no-store"}]},
    {"type": "request_query_modifier", "set": [{"name": "via", "value": "gateway"}]},
]


def test_explain_passes_the_rewrite_block_through(client) -> None:
    document = copy.deepcopy(EXAMPLE)
    document["spec"]["routes"][0]["filters"] = FILTERS
    put_draft(client, document, 1)
    response = client.post(
        "/api/console/explain",
        json={"host": "api.localhost", "method": "GET", "path": "/api/items?id=7"},
        headers=CSRF,
    )
    assert response.status_code == 200
    assert response.json()["rewrite"] == {
        "original_target": "/api/items?id=7",
        "effective_target": "/orders/items?id=7&via=gateway",
        "effective_host": "orders.internal",
        "request_headers": {"set": [{"name": "x-api-version", "value": "1"}], "add": [], "remove": ["x-debug"]},
        "response_headers": {"set": [], "add": [{"name": "cache-control", "value": "no-store"}], "remove": []},
    }
    # A route without filters has no rewrite block.
    put_draft(client, EXAMPLE, 2)
    plain = client.post(
        "/api/console/explain", json={"host": "api.localhost", "method": "GET", "path": "/api/orders"}, headers=CSRF
    ).json()
    assert "rewrite" not in plain


def test_explain_on_an_invalid_draft_returns_the_validation_errors(client) -> None:
    put_draft(client, broken_example(), 1)
    body = client.post(
        "/api/console/explain", json={"host": "api.localhost", "method": "GET", "path": "/api"}, headers=CSRF
    ).json()
    assert body["valid"] is False
    assert body["errors"][0]["code"] == "INVALID_MATCH"


def test_explain_unknown_listener_is_a_400_problem(client) -> None:
    response = client.post(
        "/api/console/explain",
        json={"host": "api.localhost", "method": "GET", "path": "/api", "listener": "missing"},
        headers=CSRF,
    )
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_explain_request"
    assert response.json()["errors"][0]["code"] == "UNKNOWN_LISTENER"


@pytest.mark.parametrize(
    ("field", "value", "pointer"),
    [
        ("host", "api.localhost; rm -rf /", "/host"),
        ("host", "", "/host"),
        ("method", "get", "/method"),
        ("method", "GET\nX", "/method"),
        ("path", "no-slash", "/path"),
        ("path", "/a b", "/path"),
        ("path", "/" + "a" * 2048, "/path"),
        ("listener", "--config", "/listener"),
        ("headers", [{"name": "X-A", "value": "a\r\nb"}], "/headers/0/value"),
        ("headers", [{"name": "Bad Name", "value": "x"}], "/headers/0/name"),
        ("headers", [{"name": "X", "value": "y"}] * 33, "/headers"),
        # NUL, CR/LF, trailing newline and non-ASCII in every field that reaches gatewayd's argv.
        ("host", "api.local\x00host", "/host"),
        ("host", "api.localhost\n", "/host"),
        ("host", "api\u00e9.localhost", "/host"),
        ("host", "a" * 262, "/host"),
        ("method", "GE\x00T", "/method"),
        ("method", "GET\n", "/method"),
        ("method", "G\u00c9T", "/method"),
        ("path", "/a\x00b", "/path"),
        ("path", "/api\r\n", "/path"),
        ("path", "/caf\u00e9", "/path"),
        ("listener", "http\x00", "/listener"),
        ("listener", "http\n", "/listener"),
        ("listener", "h\u00e9", "/listener"),
        ("headers", [{"name": "X-A", "value": "a\x00b"}], "/headers/0/value"),
        ("headers", [{"name": "X-A", "value": "a\rb"}], "/headers/0/value"),
        ("headers", [{"name": "X-A", "value": "a\n"}], "/headers/0/value"),
        ("headers", [{"name": "X-A", "value": "caf\u00e9"}], "/headers/0/value"),
        ("headers", [{"name": "X-A", "value": "a\x7f"}], "/headers/0/value"),
        ("headers", [{"name": "X-A", "value": "a" * 1025}], "/headers/0/value"),
        ("headers", [{"name": "X\x00A", "value": "x"}], "/headers/0/name"),
        ("headers", [{"name": "X-A\n", "value": "x"}], "/headers/0/name"),
        ("headers", [{"name": "X-\u00c9", "value": "x"}], "/headers/0/name"),
        ("headers", [{"name": "X" * 65, "value": "x"}], "/headers/0/name"),
        ("headers", [{"name": "", "value": "x"}], "/headers/0/name"),
    ],
)
def test_explain_rejects_unsafe_input_before_running_gatewayd(
    make_client, fake_gatewayd: Callable[[str], Path], tmp_path: Path, field, value, pointer
) -> None:
    ran = tmp_path / "gatewayd-ran"
    client = make_client(gatewayd=GatewaydRunner(fake_gatewayd(f"open({str(ran)!r}, 'w').close()")))
    sign_in_and_change_password(client)
    body = {"host": "api.localhost", "method": "GET", "path": "/api", "headers": []}
    body[field] = value
    response = client.post("/api/console/explain", json=body, headers=CSRF)
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_request"
    assert response.json()["errors"][0]["pointer"] == pointer
    assert not ran.exists()


def test_explain_rejects_unknown_fields_and_wrong_types(client) -> None:
    for body in (
        {"host": "a", "method": "GET", "path": "/", "extra": 1},
        {"host": 1, "method": "GET", "path": "/"},
        {"host": "a", "method": "GET", "path": "/", "headers": [{"name": "X", "value": "y", "more": 1}]},
        {"host": "a", "method": "GET", "path": "/", "headers": "X: y"},
    ):
        response = client.post("/api/console/explain", json=body, headers=CSRF)
        assert (response.status_code, response.json()["code"]) == (400, "invalid_request")


def test_diff_lists_changes_against_the_base(client) -> None:
    put_draft(client, broken_example(), 1)
    assert client.get("/api/console/diff").json() == {
        "version": 2,
        "changes": [
            {"op": "replace", "pointer": "/spec/routes/0/matches/0/path/value", "before": "/api", "after": "/api?x"}
        ],
    }


@pytest.mark.parametrize(
    ("body", "timeout", "status", "code"),
    [
        ("time.sleep(30)", 0.5, 504, "gatewayd_timeout"),
        # The default 5 s leaves the fake's Python start-up enough time even on a busy machine.
        ("sys.stdout.write('x' * (2 * 1024 * 1024))", 5.0, 502, "gatewayd_output_too_large"),
        ("os.kill(os.getpid(), 9)", 5.0, 502, "gatewayd_failed"),
    ],
)
def test_gatewayd_failures_become_safe_problems(
    make_client, fake_gatewayd: Callable[[str], Path], body: str, timeout: float, status: int, code: str
) -> None:
    client = make_client(gatewayd=GatewaydRunner(fake_gatewayd(body), timeout=timeout))
    sign_in_and_change_password(client)
    response = client.post("/api/console/validate", headers=CSRF)
    assert response.status_code == status
    assert response.json()["code"] == code
    assert "Traceback" not in response.text


def test_validate_leaves_no_temp_files(client, tmp_path, monkeypatch) -> None:
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    client.post("/api/console/validate", headers=CSRF)
    assert list((tmp_path / "tmp").iterdir()) == []


# --- the forced-change gate on every console route ---------------------------------------------------

CONSOLE_ROUTES = [
    ("GET", "/api/console/context", {}),
    ("GET", "/api/console/draft", {}),
    ("PUT", "/api/console/draft", {"content": json.dumps(EXAMPLE), "headers": {**CSRF, "If-Match": '"1"'}}),
    ("POST", "/api/console/validate", {}),
    (
        "POST",
        "/api/console/explain",
        {"json": {"host": "api.localhost", "method": "GET", "path": "/api", "headers": []}},
    ),
    ("GET", "/api/console/diff", {}),
]


def _call(client, method: str, path: str, options: dict):
    options = {"headers": CSRF, **options}
    return client.request(method, path, **options)


@pytest.mark.parametrize(("method", "path", "options"), CONSOLE_ROUTES)
def test_every_console_route_needs_a_session(make_client, method, path, options) -> None:
    response = _call(make_client(), method, path, options)
    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


@pytest.mark.parametrize(("method", "path", "options"), CONSOLE_ROUTES)
def test_every_console_route_is_locked_while_the_default_password_is_set(make_client, method, path, options) -> None:
    client = make_client()
    sign_in(client)
    response = _call(client, method, path, options)
    assert response.status_code == 403
    assert response.json()["code"] == "password_change_required"
    # Nothing was changed behind the gate.
    assert client.app.state.services.drafts.get().version == 1


def test_gate_runs_before_the_body_is_read(make_client) -> None:
    client = make_client()
    headers = {**CSRF, "If-Match": '"1"', "Content-Type": "application/json"}
    for method, path in (("PUT", "/api/console/draft"), ("POST", "/api/console/explain")):
        response = client.request(method, path, content=b"{nope", headers=headers)
        assert response.status_code == 401, (method, path)
    sign_in(client)
    for method, path in (("PUT", "/api/console/draft"), ("POST", "/api/console/explain")):
        response = client.request(method, path, content=b"{nope", headers=headers)
        assert response.status_code == 403, (method, path)


def test_the_gate_answers_before_an_oversized_explain_body_is_read(make_client) -> None:
    client = make_client()
    headers = {**CSRF, "Content-Type": "application/json"}
    response = client.post("/api/console/explain", content=b'"' + b"x" * (1024 * 1024) + b'"', headers=headers)
    assert response.status_code == 401


def test_explain_rejects_bodies_over_64_kib(client) -> None:
    body = json.dumps({"host": "a", "method": "GET", "path": "/", "pad": "x" * (64 * 1024)}).encode()
    response = client.post("/api/console/explain", content=body, headers={**CSRF, "Content-Type": "application/json"})
    assert response.status_code == 413
    assert response.json()["code"] == "request_too_large"


def test_explain_rejects_a_streamed_body_over_64_kib(client) -> None:
    def chunks():
        for _ in range(3):
            yield b" " * (32 * 1024)

    response = client.post("/api/console/explain", content=chunks(), headers={**CSRF, "Content-Type": "application/json"})
    assert response.status_code == 413
    assert response.json()["code"] == "request_too_large"


@pytest.mark.parametrize("body", [b"{nope", b"", b"[1]", b"\xff", b"null"])
def test_explain_malformed_bodies_are_400_invalid_request(client, body: bytes) -> None:
    response = client.post("/api/console/explain", content=body, headers={**CSRF, "Content-Type": "application/json"})
    assert (response.status_code, response.json()["code"]) == (400, "invalid_request")


def test_explain_cannot_have_version_or_valid_overridden_by_gatewayd(make_client, fake_gatewayd) -> None:
    script = 'print(json.dumps({"version": 999, "valid": False, "route": "r"}))'
    client = make_client(gatewayd=GatewaydRunner(fake_gatewayd(script)))
    sign_in_and_change_password(client)
    body = client.post(
        "/api/console/explain", json={"host": "a", "method": "GET", "path": "/"}, headers=CSRF
    ).json()
    assert (body["version"], body["valid"], body["route"]) == (1, True, "r")


def test_put_streaming_body_over_4_mib_is_413_without_content_length(client) -> None:
    def chunks():
        for _ in range(5):
            yield b" " * (1024 * 1024)

    response = client.put(
        "/api/console/draft", content=chunks(), headers={**CSRF, "If-Match": '"1"', "Content-Type": "application/json"}
    )
    assert "content-length" not in response.request.headers
    assert response.status_code == 413
    assert response.json()["code"] == "draft_too_large"
    assert client.get("/api/console/draft").json()["version"] == 1


def test_the_gate_is_a_router_level_dependency() -> None:
    from fastapi.routing import APIRoute

    from zaaf_console.api_auth import active_session
    from zaaf_console.api_console import router

    assert any(dep.dependency is active_session for dep in router.dependencies)
    assert {route.path for route in router.routes if isinstance(route, APIRoute)} == {
        "/api/console/context",
        "/api/console/draft",
        "/api/console/validate",
        "/api/console/explain",
        "/api/console/diff",
    }


# --- hostile drafts ---------------------------------------------------------------------------------


def nested(depth: int) -> bytes:
    return b'{"a":' * depth + b"1" + b"}" * depth


@pytest.mark.parametrize("depth", [65, 500, 200_000])
def test_put_rejects_deeply_nested_json_without_a_500(client, depth: int) -> None:
    response = client.put("/api/console/draft", content=nested(depth), headers={**CSRF, "If-Match": '"1"'})
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_draft"
    assert "Traceback" not in response.text
    assert client.get("/api/console/draft").json()["version"] == 1


def test_put_rejects_deeply_nested_arrays_too(client) -> None:
    body = b'{"a":' + b"[" * 100_000 + b"]" * 100_000 + b"}"
    response = client.put("/api/console/draft", content=body, headers={**CSRF, "If-Match": '"1"'})
    assert (response.status_code, response.json()["code"]) == (400, "invalid_draft")


def test_put_accepts_reasonable_nesting_and_the_diff_still_works(client) -> None:
    document = json.loads(nested(64))  # exactly the limit
    assert put_draft(client, document, 1).status_code == 200
    assert client.get("/api/console/diff").status_code == 200
    assert client.post("/api/console/validate", headers=CSRF).status_code == 200


@pytest.mark.parametrize("body", [b'{"a": NaN}', b'{"a": Infinity}', b'{"a": -Infinity}'])
def test_put_rejects_non_finite_numbers(client, body: bytes) -> None:
    response = client.put("/api/console/draft", content=body, headers={**CSRF, "If-Match": '"1"'})
    assert (response.status_code, response.json()["code"]) == (400, "invalid_draft")


def test_put_rejects_lone_surrogates_that_cannot_be_stored(client) -> None:
    body = b'{"a": "\\ud800"}'  # a JSON escape for half a surrogate pair
    response = client.put("/api/console/draft", content=body, headers={**CSRF, "If-Match": '"1"'})
    assert (response.status_code, response.json()["code"]) == (400, "invalid_draft")
    assert client.get("/api/console/draft").json()["version"] == 1


def test_a_failing_draft_write_is_a_safe_500_and_keeps_the_old_draft(client, monkeypatch) -> None:
    def boom(path, draft):
        raise OSError(28, "No space left on device", "/Users/secret/state/draft.json")

    monkeypatch.setattr("zaaf_console.drafts._save", boom)
    response = put_draft(client, broken_example(), 1)
    assert response.status_code == 500
    assert response.json()["code"] == "draft_write_failed"
    assert "secret" not in response.text and "space" not in response.text
    assert client.get("/api/console/draft").json()["version"] == 1


def test_a_recursion_error_while_diffing_is_a_safe_500(client, monkeypatch) -> None:
    def boom(base, draft):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr("zaaf_console.api_console.diff", boom)
    response = client.get("/api/console/diff")
    assert response.status_code == 500
    assert response.json()["code"] == "diff_failed"
    assert "recursion" not in response.text.lower()


# --- gatewayd failures stay behind safe messages ------------------------------------------------------


def runner_client(make_client, script: Path, **options):
    client = make_client(gatewayd=GatewaydRunner(script, **options))
    sign_in_and_change_password(client)
    return client


EXPLAIN_BODY = {"host": "api.localhost", "method": "GET", "path": "/api", "headers": []}


@pytest.mark.parametrize("route", ["validate", "explain"])
def test_gatewayd_stderr_and_temp_paths_never_reach_the_response(make_client, fake_gatewayd, route: str) -> None:
    script = fake_gatewayd(
        "sys.stderr.write('LEAK-STDERR ' + sys.argv[2] + ' /Users/secret')\n"
        "sys.stdout.write('LEAK-STDOUT')\n"
        "sys.exit(3)"
    )
    client = runner_client(make_client, script)
    response = client.post(f"/api/console/{route}", headers=CSRF, **({"json": EXPLAIN_BODY} if route == "explain" else {}))
    assert (response.status_code, response.json()["code"]) == (502, "gatewayd_failed")
    for leak in ("LEAK", "zaaf-console-", "config.json", "secret", "Traceback"):
        assert leak not in response.text


def test_gatewayd_that_cannot_start_is_a_safe_502(make_client, tmp_path: Path) -> None:
    client = runner_client(make_client, tmp_path / "missing" / "gatewayd-binary")
    response = client.post("/api/console/validate", headers=CSRF)
    assert (response.status_code, response.json()["code"]) == (502, "gatewayd_failed")
    assert "missing" not in response.text and str(tmp_path) not in response.text


@pytest.mark.parametrize(
    ("body", "timeout", "status", "code"),
    [
        ("time.sleep(30)", 0.5, 504, "gatewayd_timeout"),
        ("sys.stdout.write('x' * (2 * 1024 * 1024))", 5.0, 502, "gatewayd_output_too_large"),
        ("os.kill(os.getpid(), 9)", 5.0, 502, "gatewayd_failed"),
        ("sys.stdout.write('not json')", 5.0, 502, "gatewayd_failed"),
    ],
)
def test_explain_gatewayd_failures_become_safe_problems(
    make_client, fake_gatewayd: Callable[[str], Path], body: str, timeout: float, status: int, code: str
) -> None:
    client = runner_client(make_client, fake_gatewayd(body), timeout=timeout)
    response = client.post("/api/console/explain", json=EXPLAIN_BODY, headers=CSRF)
    assert (response.status_code, response.json()["code"]) == (status, code)


def test_exit_2_from_explain_is_a_400_and_from_validate_a_502(make_client, fake_gatewayd) -> None:
    errors = [{"code": "UNKNOWN_LISTENER", "message": "no listener has this ID", "pointer": ""}]
    script = fake_gatewayd(f"print(json.dumps({{'valid': False, 'errors': {errors!r}}}))\nsys.exit(2)")
    client = runner_client(make_client, script)
    explained = client.post("/api/console/explain", json=EXPLAIN_BODY, headers=CSRF)
    assert (explained.status_code, explained.json()["code"]) == (400, "invalid_explain_request")
    assert explained.json()["errors"] == errors
    validated = client.post("/api/console/validate", headers=CSRF)
    assert (validated.status_code, validated.json()["code"]) == (502, "gatewayd_failed")
