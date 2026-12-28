from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

import httpx2
import pytest
from conftest import FakeClock
from fake_control_plane import Call, FakeControlPlane
from fake_idp import CLIENT_ID, FakeIdp
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from zaaf_console_managed import forward
from zaaf_console_managed.forward import ALLOW_LIST, ControlPlane, QueryParam, Route, match
from zaaf_console_managed.oidc import OidcClient, pkce_challenge
from zaaf_console_managed.problems import install_problem_handlers
from zaaf_console_managed.security import CSP, ConsoleSecurity
from zaaf_console_managed.sessions import Session, SessionStore
from zaaf_console_managed.settings import SessionSettings, parse_settings

ORIGIN = "https://console.example.com"
SET = "0b0f4a4e-2d63-4c52-9d7e-6a1f0c0e9a11"
ROLLOUT = "7c2a64f0-0e1c-4c59-8f55-4f6d1c1f2b33"
POST_ROUTE = Route("POST", "/sets/{set}/echo", "/deployment-sets/{set}/echo", timeout=20.0)
SLOW_GET = Route("GET", "/slow", "/slow", timeout=0.05)
SLOW_PUT = Route("PUT", "/slow", "/slow", timeout=0.05)
# A peer that "never answers" in these tests answers after LATE seconds with something no assertion expects, so a
# deadline that went missing ends in a failed assertion within seconds and not in a test that hangs.
LATE = 3.0
HEADERS = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json"}
METHODS = ["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"]


@dataclass
class Stack:
    client: TestClient
    app: FastAPI
    cp: FakeControlPlane
    idp: FakeIdp
    clock: FakeClock
    sessions: SessionStore
    session: Session
    session2: Session
    ended: list[str]
    plane: ControlPlane
    oidc: OidcClient


@contextmanager
def build_stack(
    idp: FakeIdp, clock: FakeClock, *, routes: tuple[Route, ...] = ALLOW_LIST, transport: Any = None, security: bool = True,
    step_up: dict[str, Any] | None = None,
) -> Iterator[Stack]:
    settings = parse_settings({
        "public_origin": ORIGIN, "control_plane": {"url": "https://control.internal:8470"},
        "oidc": {"issuer": idp.issuer, "client_id": CLIENT_ID, "ca_file": str(idp.ca_file)},
        **({"step_up": step_up} if step_up is not None else {}),
    })
    oidc = OidcClient(settings.oidc, redirect_uri=settings.redirect_uri, post_logout_redirect_uri=ORIGIN + "/", clock=clock)

    async def sign_in() -> tuple[Any, Any]:
        url = await oidc.authorization_url(state="s", nonce="n", challenge=pkce_challenge("v" * 64))
        return await oidc.exchange_code(idp.authorize(url)["code"], "v" * 64, "n")

    tokens, identity = asyncio.run(sign_in())
    clock.now = tokens.access_expires_at - 3600  # the IdP stamps real time; the fake clock follows it
    tokens.access_expires_at = clock() + 3600
    sessions = SessionStore(SessionSettings(), clock)
    session = sessions.create(identity, tokens, stepped_up=True)
    session2 = sessions.create(identity, replace(tokens), stepped_up=True)
    cp = FakeControlPlane()
    plane = ControlPlane(settings, oidc, routes=routes, transport=transport or httpx2.ASGITransport(app=cp), clock=clock)
    ended: list[str] = []

    def on_end(s: Session) -> None:
        ended.append(s.id)
        sessions.delete(s.id)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    install_problem_handlers(app)
    if security:
        app.add_middleware(ConsoleSecurity, settings=settings)

    @app.api_route("/api/managed/{path:path}", methods=METHODS)
    async def managed(request: Request, path: str):  # noqa: ANN202
        chosen = session2 if request.headers.get("x-test-session") == "2" else session
        return await plane.handle(request, chosen, path, on_end)

    with TestClient(app, base_url=ORIGIN) as client:
        yield Stack(client, app, cp, idp, clock, sessions, session, session2, ended, plane, oidc)
    asyncio.run(plane.close())


@pytest.fixture
def stack(idp: FakeIdp, clock: FakeClock) -> Iterator[Stack]:
    with build_stack(idp, clock, routes=(*ALLOW_LIST, POST_ROUTE)) as built:
        built.cp.script_real_shapes(SET, ROLLOUT)
        yield built


@pytest.fixture
def bare(idp: FakeIdp, clock: FakeClock) -> Iterator[Stack]:
    """The forwarder without the security middleware: what it enforces on its own."""
    with build_stack(idp, clock, routes=(*ALLOW_LIST, POST_ROUTE), security=False) as built:
        built.cp.script_real_shapes(SET, ROLLOUT)
        yield built


def code_of(response: httpx2.Response) -> str:
    return response.json()["code"]


def refresh_grants(idp: FakeIdp) -> int:
    return sum(1 for call in idp.token_calls if call["grant_type"] == "refresh_token")


def mock_answer(answer: httpx2.Response) -> Callable[[httpx2.Request], httpx2.Response]:
    return lambda request: answer


async def burst(stack: Stack, count: int, inside: int, headers: Callable[[int], dict[str, str]] = lambda i: {}) -> list[httpx2.Response]:
    """`count` simultaneous GETs; `inside` of them reach the control plane and wait at a gate there (no
    sleeping), the rest must be answered without reaching it. Then the gate opens."""
    stack.cp.gate = asyncio.Event()
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=stack.app), base_url=ORIGIN) as client:
        tasks = [asyncio.create_task(client.get("/api/managed/me", headers=headers(i))) for i in range(count)]
        for _ in range(200_000):
            if stack.cp.entered >= inside and sum(task.done() for task in tasks) >= count - inside:
                break
            await asyncio.sleep(0)
        else:
            raise AssertionError("the burst did not settle")
        stack.cp.gate.set()
        return list(await asyncio.gather(*tasks))


# --- the allow-list ----------------------------------------------------------------------------------
# Every target below was checked against the routes on main (app.py, nodes.py, rollouts.py, set_policy.py).

GOOD = [
    ("/me", "/api/v1/me", ""),
    ("/sets", "/api/v1/deployment-sets", ""),
    (f"/sets/{SET}", f"/api/v1/deployment-sets/{SET}", ""),
    (f"/sets/{SET}/revisions?before=7&limit=50", f"/api/v1/deployment-sets/{SET}/revisions", "before=7&limit=50"),
    (f"/sets/{SET}/revisions/12", f"/api/v1/deployment-sets/{SET}/revisions/12", ""),
    (f"/sets/{SET}/rollouts?limit=5", f"/api/v1/deployment-sets/{SET}/rollouts", "limit=5"),
    (f"/sets/{SET}/rollouts/{ROLLOUT}", f"/api/v1/deployment-sets/{SET}/rollouts/{ROLLOUT}", ""),
    (f"/sets/{SET}/policy", f"/api/v1/deployment-sets/{SET}/policy", ""),
    (f"/sets/{SET}/nodes?after=node-1&limit=100", f"/api/v1/deployment-sets/{SET}/nodes", "after=node-1&limit=100"),
    (f"/sets/{SET}/nodes?limit=500", f"/api/v1/deployment-sets/{SET}/nodes", "limit=500"),
    (f"/audit?set_id={SET}&action=revision.publish&actor=alice&result=ok&before=9&limit=50", "/api/v1/audit",
     f"set_id={SET}&action=revision.publish&actor=alice&result=ok&before=9&limit=50"),
]
FILTERED = {"set-cookie": "evil=1", "location": "/x", "www-authenticate": "Bearer", "x-evil": "1", "access-control-allow-origin": "*",
            "content-security-policy": "default-src *", "x-frame-options": "ALLOWALL", "content-disposition": "attachment",
            "strict-transport-security": "max-age=0", "cache-control": "public, max-age=999", "refresh": "0;url=https://evil.example.com/"}
FORWARDED_BY_HTTP_CLIENT = {"accept", "accept-encoding", "authorization", "connection", "host", "user-agent"}


@pytest.mark.parametrize("browser, target, query", GOOD)
def test_every_get_route_forwards_with_the_users_token(stack: Stack, browser: str, target: str, query: str) -> None:
    stack.cp.on("GET", target, 200, {"ok": True}, {"ETag": '"3"', **{k.title(): v for k, v in FILTERED.items()}})
    response = stack.client.get(
        "/api/managed" + browser,
        headers={"Cookie": "__Host-zaaf_session=abc", "Authorization": "Bearer browser-token", "X-Other": "1", "X-HTTP-Method-Override": "DELETE",
                 "X-Forwarded-For": "6.6.6.6", "If-None-Match": '"1"', "Range": "bytes=0-1", "Proxy-Authorization": "Basic eA=="},
    )
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert response.headers["etag"] == '"3"' and response.headers["content-type"] == "application/json"
    for dropped in ("set-cookie", "location", "www-authenticate", "x-evil", "access-control-allow-origin", "content-disposition", "refresh"):
        assert dropped not in response.headers
    # the console's own protections are not overridden by the control plane's headers
    assert response.headers["content-security-policy"] == CSP and response.headers["x-frame-options"] == "DENY"
    assert response.headers["cache-control"] == "no-store"
    (call,) = stack.cp.calls
    assert (call.method, call.path, call.query) == ("GET", target, query)
    assert call.headers["authorization"] == f"Bearer {stack.session.access_token}"
    assert call.headers["accept"] == "application/json"
    assert call.headers.keys() <= FORWARDED_BY_HTTP_CLIENT  # nothing of the browser's survives
    assert call.headers["host"] == "control.internal:8470" and call.body == b""


READ_ROUTES = [
    ("GET", "/me", "/me"), ("GET", "/sets", "/deployment-sets"), ("GET", "/sets/{set}", "/deployment-sets/{set}"),
    ("GET", "/sets/{set}/revisions", "/deployment-sets/{set}/revisions"),
    ("GET", "/sets/{set}/revisions/{generation}", "/deployment-sets/{set}/revisions/{generation}"),
    ("GET", "/sets/{set}/rollouts", "/deployment-sets/{set}/rollouts"),
    ("GET", "/sets/{set}/rollouts/{rollout}", "/deployment-sets/{set}/rollouts/{rollout}"),
    ("GET", "/sets/{set}/policy", "/deployment-sets/{set}/policy"),
    ("GET", "/sets/{set}/nodes", "/deployment-sets/{set}/nodes"), ("GET", "/audit", "/audit"),
]
DRAFT_ROUTES = [
    ("POST", "/sets", "/deployment-sets"),
    ("GET", "/sets/{set}/draft", "/deployment-sets/{set}/draft"),
    ("PUT", "/sets/{set}/draft", "/deployment-sets/{set}/draft"),
    ("POST", "/sets/{set}/draft/validate", "/deployment-sets/{set}/draft/validate"),
    ("POST", "/sets/{set}/publish", "/deployment-sets/{set}/publish"),
]
OPERATION_ROUTES = [
    ("POST", "/sets/{set}/rollback", "/deployment-sets/{set}/rollback"),
    ("POST", "/sets/{set}/rollouts/{rollout}/halt", "/deployment-sets/{set}/rollouts/{rollout}/halt"),
    ("POST", "/sets/{set}/rollouts/{rollout}/promote", "/deployment-sets/{set}/rollouts/{rollout}/promote"),
    ("PUT", "/sets/{set}/policy", "/deployment-sets/{set}/policy"),
]


def test_the_allow_list_is_exactly_these_routes() -> None:
    assert [(r.method, r.path, r.target) for r in ALLOW_LIST] == READ_ROUTES + DRAFT_ROUTES + OPERATION_ROUTES
    queries = {r.path: [(q.name, q.kind, q.max_len, q.maximum) for q in r.query] for r in ALLOW_LIST if r.query}
    paging = [("before", "int", 0, 200), ("limit", "limit", 0, 200)]
    assert queries == {
        "/sets/{set}/revisions": paging, "/sets/{set}/rollouts": paging,
        "/sets/{set}/nodes": [("after", "node", 0, 200), ("limit", "limit", 0, 500)],  # nodes.py PAGE_MAX = 500
        "/audit": [("set_id", "uuid", 0, 200), ("action", "text", 64, 200), ("actor", "text", 255, 200), ("result", "text", 16, 200),
                   ("before", "int", 0, 200), ("limit", "limit", 0, 200)],
    }  # no write route takes a query parameter: the calls are addressed by path alone


def test_real_control_plane_answers_pass_through_with_their_etags(stack: Stack) -> None:
    """The shapes of the real routes: ETag on the revision list (generation), the rollout and the policy (version)."""
    for browser, etag in ((f"/sets/{SET}/revisions", '"3"'), (f"/sets/{SET}/rollouts/{ROLLOUT}", '"7"'), (f"/sets/{SET}/policy", '"2"')):
        response = stack.client.get("/api/managed" + browser)
        assert response.status_code == 200 and response.headers["etag"] == etag
    assert "etag" not in stack.client.get(f"/api/managed/sets/{SET}").headers
    body = stack.client.get(f"/api/managed/sets/{SET}/nodes").json()
    assert {"desired", "rollout", "summary", "items", "next_after"} <= body.keys()


NOT_FOUND = [
    ("GET", "/nothing"), ("GET", ""), ("GET", "/"), ("GET", "//sets"), ("GET", "/sets/"), ("GET", "/sets//revisions"),
    ("GET", f"/sets/{SET}/extra"), ("GET", f"/sets/{SET}/revisions/1/extra"), ("GET", f"/sets/{SET}/revisions/"),
    ("GET", f"/sets/%2e%2e/{SET}"), ("GET", f"/sets/{SET}%2f..%2fme"), ("GET", f"/sets/{SET}/%2e%2e/me"),
    ("GET", "/sets/not-a-uuid"), ("GET", f"/sets/{SET.upper()}"), ("GET", f"/sets/{SET.replace('-', '')}"), ("GET", f"/sets/{SET}x"),
    ("GET", f"/sets/{SET}%20"), ("GET", f"/sets/%20{SET}"), ("GET", f"/sets/{SET}%0a"), ("GET", f"/sets/%7B{SET}%7D"), ("GET", f"/sets/urn:uuid:{SET}"),
    ("GET", f"/sets/{SET}%00"), ("GET", f"/sets/{SET}%3Fx=1"), ("GET", f"/sets/{SET}%23"), ("GET", f"/sets/{SET}%5c..%5cme"),
    ("GET", f"/sets/{SET[:-1]}"), ("GET", f"/sets/{SET}0"), ("GET", "/sets/00000000-0000-0000-0000-00000000000g"),
    ("GET", f"/sets/{SET}/revisions/0"), ("GET", f"/sets/{SET}/revisions/01"), ("GET", f"/sets/{SET}/revisions/+1"), ("GET", f"/sets/{SET}/revisions/-1"),
    ("GET", f"/sets/{SET}/revisions/1_0"), ("GET", f"/sets/{SET}/revisions/9223372036854775808"), ("GET", f"/sets/{SET}/revisions/{10**30}"),
    ("GET", f"/sets/{SET}/revisions/x"), ("GET", f"/sets/{SET}/revisions/1.0"), ("GET", f"/sets/{SET}/revisions/1e3"), ("GET", f"/sets/{SET}/revisions/0x10"),
    ("GET", f"/sets/{SET}/revisions/%D9%A1%D9%A2"), ("GET", f"/sets/{SET}/revisions/1%0a"), ("GET", f"/sets/{SET}/revisions/%201"),
    ("GET", f"/sets/{SET}/revisions/latest"), ("GET", f"/sets/{SET}/rollouts/not-a-uuid"), ("GET", f"/sets/{SET}/rollouts/{ROLLOUT}x"),
    ("GET", f"/sets/{SET}/rollouts/{ROLLOUT.upper()}"), ("GET", "/node-identities"), ("GET", "/role-assignments"), ("GET", "/health/ready"),
    ("GET", "/me/"), ("GET", "/me%2f"), ("GET", "/ME"), ("GET", f"/Sets/{SET}"),
    ("PUT", "/sets"), ("PUT", f"/sets/{SET}/publish"),
    ("POST", f"/sets/{SET}/policy"), ("DELETE", f"/sets/{SET}/policy"), ("PUT", f"/sets/{SET}/rollback"),
    ("PUT", f"/sets/{SET}/rollouts/{ROLLOUT}/promote"), ("PUT", f"/sets/{SET}/rollouts/{ROLLOUT}/halt"), ("DELETE", f"/sets/{SET}"),
    ("PATCH", f"/sets/{SET}"), ("DELETE", "/me"), ("POST", "/me"), ("HEAD", "/me"), ("POST", f"/sets/{SET}/nodes"), ("POST", "/audit"),
]


@pytest.mark.parametrize("method, path", NOT_FOUND)
def test_everything_else_is_404_and_never_reaches_the_control_plane(stack: Stack, method: str, path: str) -> None:
    response = stack.client.request(method, "/api/managed" + path, headers=HEADERS, content=b"{}")
    assert response.status_code == 404
    if method != "HEAD":
        assert code_of(response) == "not_found"
    assert stack.cp.calls == []


def test_an_encoded_slash_is_just_a_slash_and_the_target_is_always_rebuilt(stack: Stack) -> None:
    """The server decodes the path before the forwarder sees it, so this is the allowed revisions route, spelled oddly."""
    assert stack.client.get(f"/api/managed/sets/{SET}%2frevisions").status_code == 200
    assert [(c.path, c.query) for c in stack.cp.calls] == [(f"/api/v1/deployment-sets/{SET}/revisions", "")]


@pytest.mark.parametrize("path", ["/sets/../me", f"/sets/{SET}/../me", f"/sets/{SET}/./revisions", f"/sets/{SET}/revisions/../../me", "/./me", "/../me", "/me/.."])
def test_dot_segments_never_match(path: str) -> None:
    """Spelled literally here: an HTTP client may normalise them away before the server sees them."""
    assert match(ALLOW_LIST, "GET", path) is None


def test_match_returns_validated_parameters_only() -> None:
    found = match(ALLOW_LIST, "GET", f"/sets/{SET}/revisions/12")
    assert found is not None and found[1] == {"set": SET, "generation": "12"}
    assert match(ALLOW_LIST, "GET", f"/sets/{SET}/revisions/9223372036854775807") is not None
    assert match(ALLOW_LIST, "get", "/me") is None  # methods are exact


REVISIONS = f"/sets/{SET}/revisions"
NODES = f"/sets/{SET}/nodes"
BAD_QUERIES = [
    (REVISIONS, "evil=1"), (REVISIONS, "limit=0"), (REVISIONS, "limit=201"), (REVISIONS, "limit=abc"), (REVISIONS, "limit=1&limit=2"),
    (REVISIONS, "limit=1&limit=1"), (REVISIONS, "limit="), (REVISIONS, "limit"), (REVISIONS, "limit=-1"), (REVISIONS, "limit=010"),
    (REVISIONS, "limit=1e1"), (REVISIONS, "limit=%2B5"), (REVISIONS, "limit=5%0d%0aX-Evil:1"), (REVISIONS, "limit=5%26before=1x"),
    (REVISIONS, "limit=%D9%A5"), (REVISIONS, "LIMIT=5"), (REVISIONS, "limit%5B%5D=5"), (REVISIONS, "limit=5;before=3"),
    (REVISIONS, "before=0"), (REVISIONS, "before=-1"), (REVISIONS, "before=1.5"), (REVISIONS, "limit=%20"), (REVISIONS, "before=1&before=2"),
    (REVISIONS, "before=9223372036854775808"), (REVISIONS, f"before={10**40}"), (REVISIONS, "before=" + "9" * 5000),
    (f"/sets/{SET}/rollouts", "limit=201"), (f"/sets/{SET}/rollouts", "after=x"), (f"/sets/{SET}/rollouts/{ROLLOUT}", "limit=1"),
    (f"/sets/{SET}/policy", "limit=1"), (f"/sets/{SET}", "x=1"), ("/me", "x=1"), ("/sets", "limit=1"),
    (NODES, "limit=0"), (NODES, "limit=501"), (NODES, "before=1"), (NODES, "after=Node"), (NODES, "after=-x"), (NODES, "after=" + "a" * 64),
    (NODES, "after=a%2Fb"), (NODES, "after="), (NODES, "after=a&after=b"),
    ("/audit", "set_id=nope"), ("/audit", f"set_id={SET.upper()}"), ("/audit", f"set_id={SET}&set_id={SET}"), ("/audit", "action="),
    ("/audit", "action=" + "a" * 65), ("/audit", "actor=" + "a" * 256), ("/audit", "result=" + "a" * 17), ("/audit", "action=a%0ab"),
    ("/audit", "actor=%00"), ("/audit", "actor=%7f"), ("/audit", "result=a%1fb"), ("/audit", "limit=201"), ("/audit", "after=x"),
]


@pytest.mark.parametrize("path, query", BAD_QUERIES)
def test_bad_query_parameters_are_400_locally(stack: Stack, path: str, query: str) -> None:
    response = stack.client.get(f"/api/managed{path}?{query}")
    assert response.status_code == 400 and code_of(response) == "request_invalid"
    assert stack.cp.calls == []


def test_the_query_is_rebuilt_from_validated_values_in_the_routes_order(stack: Stack) -> None:
    assert stack.client.get(f"/api/managed/audit?limit=7&actor=a%26set_id%3Dx&action=a+b%2Fc&result=ok&before=3").status_code == 200
    (call,) = stack.cp.calls
    # the encoded "&" and "=" stay inside one value; nothing is appended; the order is the route's
    assert call.query == "action=a+b%2Fc&actor=a%26set_id%3Dx&result=ok&before=3&limit=7"
    assert call.param_list == [("action", "a b/c"), ("actor", "a&set_id=x"), ("result", "ok"), ("before", "3"), ("limit", "7")]


def test_text_parameters_may_carry_non_ascii_and_stay_one_value(stack: Stack) -> None:
    assert stack.client.get("/api/managed/audit", params={"actor": "Zoë \u202e rtl"}).status_code == 200
    assert stack.cp.calls[0].param_list == [("actor", "Zoë \u202e rtl")]


def test_a_malformed_path_is_never_reported_as_a_set_in_the_log(stack: Stack, capsys: pytest.CaptureFixture[str]) -> None:
    stack.client.get("/api/managed/sets/not-a-uuid")
    log = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert "set_id" not in log and log["code"] == "not_found"


# --- the route table itself ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ("GET", "/sets/{unknown}", "/x/{unknown}"), ("GET", "/sets/{set}/", "/x/{set}"), ("GET", "sets", "/x"), ("GET", "/sets/{set}", "x"),
        ("GET", "/sets/{set}", "/x"), ("GET", "/sets", "/x/{set}"), ("GET", "/sets/x{set}", "/x/{set}"), ("GET", "/sets/{set}{rollout}", "/x/{set}{rollout}"),
        ("PATCH", "/sets", "/x"), ("get", "/sets", "/x"), ("GET", "/sets/{set}/{generation}", "/x/{generation}/{set}"),
    ],
)
def test_a_malformed_route_is_refused_when_it_is_built(args: tuple[str, str, str]) -> None:
    with pytest.raises(ValueError, match="malformed route"):
        Route(*args)


def test_route_table_is_well_formed() -> None:
    assert len({(r.method, r.path) for r in ALLOW_LIST}) == len(ALLOW_LIST)
    assert all(isinstance(q, QueryParam) for route in ALLOW_LIST for q in route.query)
    writes = {("POST", "/sets"), ("PUT", "/sets/{set}/draft"), ("POST", "/sets/{set}/draft/validate"), ("POST", "/sets/{set}/publish"),
              ("POST", "/sets/{set}/rollback"), ("POST", "/sets/{set}/rollouts/{rollout}/halt"),
              ("POST", "/sets/{set}/rollouts/{rollout}/promote"), ("PUT", "/sets/{set}/policy")}
    assert {(r.method, r.path) for r in ALLOW_LIST if r.method != "GET"} == writes  # every other row is a read
    for route in ALLOW_LIST:  # 10 s for reads, 20 s for every write
        expected = forward.WRITE_TIMEOUT_SECONDS if (route.method, route.path) in writes else forward.READ_TIMEOUT_SECONDS
        assert route.timeout == expected, (route.method, route.path)
    assert [r.path for r in ALLOW_LIST if r.body_guard is not None] == [
        "/sets/{set}/publish", "/sets/{set}/rollouts/{rollout}/halt", "/sets/{set}/rollouts/{rollout}/promote",
    ]
    # Always behind a step-up: promote, rollback and the policy. Publish only for an immediate rollout (its guard says so);
    # halt never (stopping a rollout is the safe direction).
    assert [r.path for r in ALLOW_LIST if r.step_up] == ["/sets/{set}/rollback", "/sets/{set}/rollouts/{rollout}/promote", "/sets/{set}/policy"]


def test_the_limits_are_the_spec_numbers() -> None:
    assert (forward.READ_TIMEOUT_SECONDS, forward.WRITE_TIMEOUT_SECONDS) == (10.0, 20.0)
    assert (forward.MAX_REQUEST_BYTES, forward.MAX_RESPONSE_BYTES) == (4 * 1024 * 1024, 8 * 1024 * 1024)
    assert (forward.PER_SESSION_LIMIT, forward.GLOBAL_LIMIT, forward.REFRESH_BEFORE_EXPIRY_SECONDS) == (6, 64, 60.0)
    assert forward.API_PREFIX == "/api/v1"


# --- bodies and If-Match (every mutating route uses this path) -------------


def test_a_mutation_forwards_the_body_if_match_and_nothing_else(stack: Stack) -> None:
    stack.cp.on_call("POST", f"/api/v1/deployment-sets/{SET}/echo", lambda call: (201, {"echo": call.json()}, {"ETag": '"4"', "Location": "/x"}))
    response = stack.client.post(
        f"/api/managed/sets/{SET}/echo", content=json.dumps({"a": "é"}), headers={**HEADERS, "If-Match": '"3"', "X-Evil": "1", "Cookie": "c=1", "Idempotency-Key": "k"}
    )
    assert response.status_code == 201 and response.json() == {"echo": {"a": "é"}} and "location" not in response.headers
    (call,) = stack.cp.calls
    assert call.headers["if-match"] == '"3"' and call.headers["content-type"] == "application/json"
    assert call.headers.keys() <= FORWARDED_BY_HTTP_CLIENT | {"if-match", "content-type", "content-length"}
    assert call.body == json.dumps({"a": "é"}).encode()


def test_a_body_arrives_byte_for_byte_and_the_media_type_parameters_are_normalised(stack: Stack) -> None:
    stack.cp.on("POST", f"/api/v1/deployment-sets/{SET}/echo", 200, {})
    raw = b'{"x": [1,  2], "y": "\\u00e9"}\n'
    for media_type in ("application/json; charset=utf-8", "APPLICATION/JSON", " application/json ;x=y"):
        stack.cp.calls.clear()
        assert stack.client.post(f"/api/managed/sets/{SET}/echo", content=raw, headers={**HEADERS, "Content-Type": media_type}).status_code == 200
        assert stack.cp.calls[0].body == raw and stack.cp.calls[0].headers["content-type"] == "application/json"


@pytest.mark.parametrize("media_type", ["text/plain", "application/json-patch+json", "application/jsonx", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x", ""])
def test_a_body_that_is_not_json_is_415(stack: Stack, media_type: str) -> None:
    headers = {k: v for k, v in HEADERS.items() if k != "Content-Type"}
    response = stack.client.post(f"/api/managed/sets/{SET}/echo", content=b"x", headers={**headers, **({"Content-Type": media_type} if media_type else {})})
    assert response.status_code == 415 and code_of(response) == "request_invalid"
    assert stack.cp.calls == []


@pytest.mark.parametrize("if_match", [b"x" * 65, b"\x7f", b"\xe9", b"a\x01b", b"a\x80b"])
def test_a_bad_if_match_is_400_locally(stack: Stack, if_match: bytes) -> None:
    raw = [(k.encode(), v.encode()) for k, v in HEADERS.items()] + [(b"If-Match", if_match)]
    response = stack.client.post(f"/api/managed/sets/{SET}/echo", content=b"{}", headers=httpx2.Headers(raw))
    assert response.status_code == 400 and code_of(response) == "request_invalid"
    assert stack.cp.calls == []


def test_repeated_if_match_headers_are_joined_not_dropped_and_the_total_is_capped(stack: Stack) -> None:
    stack.cp.on("PUT", f"/api/v1/deployment-sets/{SET}/draft", 200, {})
    ok = stack.client.put(f"/api/managed/sets/{SET}/draft", content=b"{}", headers=httpx2.Headers([*HEADERS.items(), ("If-Match", '"1"'), ("If-Match", '"2"')]))
    assert ok.status_code == 200 and stack.cp.calls[0].headers["if-match"] == '"1", "2"'
    long = httpx2.Headers([*HEADERS.items(), ("If-Match", '"' + "a" * 30 + '"'), ("If-Match", '"' + "b" * 30 + '"')])
    assert stack.client.put(f"/api/managed/sets/{SET}/draft", content=b"{}", headers=long).status_code == 400
    assert len(stack.cp.calls) == 1


def test_if_match_is_only_sent_when_the_browser_sent_it(stack: Stack) -> None:
    stack.cp.on("PUT", f"/api/v1/deployment-sets/{SET}/draft", 200, {})
    stack.client.put(f"/api/managed/sets/{SET}/draft", content=b"{}", headers=HEADERS)
    assert "if-match" not in stack.cp.calls[0].headers


def test_a_get_never_forwards_a_body(stack: Stack) -> None:
    assert stack.client.request("GET", "/api/managed/me", content=b'{"x":1}', headers={"Content-Type": "application/json"}).status_code == 200
    assert stack.cp.calls[0].body == b"" and "content-type" not in stack.cp.calls[0].headers


def test_content_type_and_if_match_are_checked_locally(stack: Stack) -> None:
    url = f"/api/managed/sets/{SET}/echo"
    wrong_type = stack.client.post(url, content=b"x", headers={**HEADERS, "Content-Type": "text/plain"})
    assert wrong_type.status_code == 415 and code_of(wrong_type) == "request_invalid"
    assert stack.client.post(url, content=b"{}", headers={**HEADERS, "If-Match": "x" * 65}).status_code == 400
    assert stack.cp.calls == []


def test_the_request_body_is_capped_while_streaming(stack: Stack) -> None:
    def chunks() -> Iterator[bytes]:
        for _ in range(5):
            yield b"x" * (1024 * 1024)

    response = stack.client.post(f"/api/managed/sets/{SET}/echo", content=chunks(), headers=HEADERS)
    assert response.status_code == 413 and code_of(response) == "request_invalid"
    assert stack.cp.calls == []


def drive_post(stack: Stack, chunks: int) -> tuple[list[dict[str, Any]], int]:
    """POSTs to the echo route at the ASGI layer, without the middleware, so that the body chunks are
    really pulled one at a time. Returns the messages sent and the number of body reads."""
    reads = 0
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "https", "server": ("console.example.com", 443),
        "path": f"/api/managed/sets/{SET}/echo", "raw_path": f"/api/managed/sets/{SET}/echo".encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", b"console.example.com"), (b"content-type", b"application/json")], "state": {},
    }

    async def receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        assert reads <= chunks, "the forwarder read the whole body"
        return {"type": "http.request", "body": b"x" * (1024 * 1024), "more_body": True}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(stack.app(scope, receive, send))
    return sent, reads


def test_the_forwarder_caps_the_request_body_on_its_own(bare: Stack) -> None:
    sent, reads = drive_post(bare, chunks=64)
    assert sent[0]["status"] == 413 and json.loads(sent[1]["body"])["code"] == "request_invalid"
    assert bare.cp.calls == [] and reads == 5, "the body is cut as soon as it passes 4 MiB"
    assert bare.session.in_flight == 0 and bare.plane._in_flight == 0, "a refused body gives its slot back"  # noqa: SLF001


@pytest.mark.parametrize("through_middleware", [False, True])
def test_a_client_that_leaves_during_the_body_is_not_a_server_error(
    stack: Stack, bare: Stack, through_middleware: bool, capfd: pytest.CaptureFixture[str]
) -> None:
    """The reader is gone, so the answer goes nowhere; what matters is no 500, no `unhandled_exception`, no leaked slot."""
    target = stack if through_middleware else bare
    reads = 0
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "https", "server": ("console.example.com", 443),
        "path": f"/api/managed/sets/{SET}/echo", "raw_path": f"/api/managed/sets/{SET}/echo".encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", b"console.example.com"), (b"content-type", b"application/json"), (b"origin", ORIGIN.encode()),
                    (b"x-zaaf-console", b"1")], "state": {},
    }

    async def receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if reads == 1:
            return {"type": "http.request", "body": b"{", "more_body": True}
        return {"type": "http.disconnect"}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    capfd.readouterr()
    asyncio.run(target.app(scope, receive, send))
    assert sent[0]["status"] == 400 and json.loads(sent[1]["body"])["code"] == "request_invalid"
    assert target.cp.calls == [] and target.session.in_flight == 0 and target.plane._in_flight == 0  # noqa: SLF001
    logs = capfd.readouterr().err
    assert "unhandled_exception" not in logs
    if through_middleware:
        (line,) = [json.loads(text) for text in logs.strip().splitlines()]
        assert line["event"] == "request" and line["status"] == 400


def test_a_body_that_never_arrives_is_408_and_gives_its_slot_back(bare: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow uploader holds one of its session's slots while the body is read: the read has a deadline."""
    monkeypatch.setattr(forward, "BODY_READ_SECONDS", 0.05)
    reads = 0
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "https", "server": ("console.example.com", 443),
        "path": f"/api/managed/sets/{SET}/echo", "raw_path": f"/api/managed/sets/{SET}/echo".encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", b"console.example.com"), (b"content-type", b"application/json")], "state": {},
    }

    async def receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if reads == 1:
            return {"type": "http.request", "body": b"{", "more_body": True}
        await asyncio.sleep(LATE)  # the client went quiet; a missing deadline lets it finish the body after LATE
        return {"type": "http.request", "body": b"}", "more_body": False}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def run() -> int:
        task = asyncio.create_task(bare.app(scope, receive, send))
        await asyncio.sleep(0)
        while bare.session.in_flight == 0 and not task.done():
            await asyncio.sleep(0)
        held = bare.session.in_flight  # while the body is awaited the slot is taken
        await task
        return held

    started = time.monotonic()
    held = asyncio.run(run())
    assert time.monotonic() - started < LATE / 2, "the body read ran into the end of the quiet client: no deadline"
    assert held == 1
    assert sent[0]["status"] == 408 and json.loads(sent[1]["body"])["code"] == "request_invalid"
    assert reads == 2 and bare.cp.calls == []
    assert bare.session.in_flight == 0 and bare.plane._in_flight == 0  # noqa: SLF001


@pytest.mark.parametrize("which", ["session", "global"])
def test_a_busy_refusal_does_not_read_the_request_body(bare: Stack, monkeypatch: pytest.MonkeyPatch, which: str) -> None:
    if which == "session":
        bare.session.in_flight = forward.PER_SESSION_LIMIT
    else:
        monkeypatch.setattr(forward, "GLOBAL_LIMIT", 0)
    sent, reads = drive_post(bare, chunks=0)  # any read of the body fails the test
    assert sent[0]["status"] == 429 and json.loads(sent[1]["body"])["code"] == "console_busy" and reads == 0
    assert bare.cp.calls == []
    bare.session.in_flight = 0


def test_a_body_of_exactly_4_mib_is_accepted(bare: Stack) -> None:
    bare.cp.on("POST", f"/api/v1/deployment-sets/{SET}/echo", 200, {})
    body = b'{"a":"' + b"x" * (forward.MAX_REQUEST_BYTES - 8) + b'"}'
    assert len(body) == forward.MAX_REQUEST_BYTES
    assert bare.client.post(f"/api/managed/sets/{SET}/echo", content=body, headers={"Content-Type": "application/json"}).status_code == 200
    assert len(bare.cp.calls[0].body) == forward.MAX_REQUEST_BYTES


# --- the control plane's answers ---------------------------------------------------------------------


def test_the_control_planes_problem_is_passed_through_and_ids_are_logged(stack: Stack, capsys: pytest.CaptureFixture[str]) -> None:
    body = {"type": "about:blank", "title": "Set busy.", "status": 503, "code": "set_busy", "request_id": "cp-req-1"}
    stack.cp.on("GET", f"/api/v1/deployment-sets/{SET}", 503, body, {"Retry-After": "2"})
    response = stack.client.get(f"/api/managed/sets/{SET}")
    assert response.status_code == 503 and response.json() == body
    assert response.headers["retry-after"] == "2" and response.headers["content-type"].startswith("application/problem+json")
    log = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert log["upstream_request_id"] == "cp-req-1" and log["request_id"] == response.headers["x-console-request-id"] and log["set_id"] == SET


@pytest.mark.parametrize("status, code", [(404, "deployment_set_not_found"), (404, "rollout_not_found"), (404, "revision_not_found"), (409, "rollout_not_open"), (412, "version_conflict"), (422, "request_invalid")])
def test_real_control_plane_problems_keep_status_code_and_etag(stack: Stack, status: int, code: str) -> None:
    stack.cp.on("GET", f"/api/v1/deployment-sets/{SET}", status, {"status": status, "code": code, "title": "t"}, {"ETag": '"9"'})
    response = stack.client.get(f"/api/managed/sets/{SET}")
    assert (response.status_code, code_of(response), response.headers["etag"]) == (status, code, '"9"')
    assert stack.ended == []


def test_the_control_planes_own_unknown_route_answer_is_passed_on(stack: Stack) -> None:
    stack.cp.scripted.pop(("GET", "/api/v1/me"))
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 404 and code_of(response) == "not_found"


def test_a_403_never_ends_the_session(stack: Stack) -> None:
    stack.cp.on("GET", "/api/v1/audit", 403, {"code": "forbidden", "status": 403, "title": "Forbidden.", "required_role": "viewer"})
    response = stack.client.get("/api/managed/audit")
    assert response.status_code == 403 and code_of(response) == "forbidden" and response.json()["required_role"] == "viewer"
    assert stack.ended == [] and stack.sessions.get(stack.session.id) is stack.session
    assert refresh_grants(stack.idp) == 0 and len(stack.cp.calls) == 1


def test_a_403_on_a_mutation_never_ends_the_session_or_retries(stack: Stack) -> None:
    stack.cp.on("PUT", f"/api/v1/deployment-sets/{SET}/draft", 403, {"code": "forbidden", "status": 403, "title": "Forbidden."})
    response = stack.client.put(f"/api/managed/sets/{SET}/draft", content=b"{}", headers=HEADERS)
    assert response.status_code == 403 and stack.ended == [] and len(stack.cp.calls) == 1 and refresh_grants(stack.idp) == 0


@pytest.mark.parametrize("etag, kept", [('"3"', True), ('W/"3"', True), ('""', True), ("3", False), ('"a"b"', False), ('"3", "4"', False), ('"' + "a" * 129 + '"', False), ("", False)])
def test_only_a_well_formed_etag_is_passed_on(stack: Stack, etag: str, kept: bool) -> None:
    stack.cp.on("GET", f"/api/v1/deployment-sets/{SET}/policy", 200, {}, {"ETag": etag})
    assert ("etag" in stack.client.get(f"/api/managed/sets/{SET}/policy").headers) is kept


@pytest.mark.parametrize("value, kept", [("2", True), ("0", True), ("120", True), ("soon", False), ("-1", False), ("1.5", False), ("Wed, 21 Oct 2026 07:28:00 GMT", False), ("", False), ("1" * 8, False)])
def test_only_a_number_of_seconds_is_passed_on_as_retry_after(stack: Stack, value: str, kept: bool) -> None:
    stack.cp.on("GET", f"/api/v1/deployment-sets/{SET}/policy", 503, {"code": "set_busy", "status": 503}, {"Retry-After": value})
    assert (stack.client.get(f"/api/managed/sets/{SET}/policy").headers.get("retry-after") == value) is kept


BAD_ANSWERS = {
    "html": httpx2.Response(200, content=b"<html>", headers={"content-type": "text/html"}),
    "invalid-json": httpx2.Response(200, content=b"{nope", headers={"content-type": "application/json"}),
    "empty-body": httpx2.Response(200, content=b"", headers={"content-type": "application/json"}),
    "no-content-type": httpx2.Response(200, content=b"{}"),
    "text-plain-json": httpx2.Response(200, content=b"{}", headers={"content-type": "text/plain"}),
    "javascript": httpx2.Response(200, content=b"{}", headers={"content-type": "application/javascript"}),
    "nan": httpx2.Response(200, content=b'{"a": NaN}', headers={"content-type": "application/json"}),
    "infinity": httpx2.Response(200, content=b'{"a": -Infinity}', headers={"content-type": "application/json"}),
    "two-documents": httpx2.Response(200, content=b"{} {}", headers={"content-type": "application/json"}),
    "bom": httpx2.Response(200, content=b"\xef\xbb\xbf{}", headers={"content-type": "application/json"}),
    "utf16": httpx2.Response(200, content='{"a":1}'.encode("utf-16"), headers={"content-type": "application/json"}),
    "latin1-bytes": httpx2.Response(200, content=b'{"a":"\xe9"}', headers={"content-type": "application/json"}),
    "deeply-nested": httpx2.Response(200, content=b"[" * 200_000 + b"]" * 200_000, headers={"content-type": "application/json"}),
    "error-with-html": httpx2.Response(500, content=b"<h1>boom</h1>", headers={"content-type": "text/html"}),
    "error-with-bad-json": httpx2.Response(401, content=b"{nope", headers={"content-type": "application/problem+json"}),
    "no-content-with-body": httpx2.Response(204, content=b"{}", headers={"content-type": "application/json"}),
    "accepted": httpx2.Response(202, content=b"", headers={"content-type": "application/json"}),
    "redirect-302": httpx2.Response(302, content=b"{}", headers={"content-type": "application/json", "location": "https://evil.example.com/"}),
    "redirect-301": httpx2.Response(301, content=b"{}", headers={"content-type": "application/json", "location": "https://evil.example.com/"}),
    "redirect-307": httpx2.Response(307, content=b"{}", headers={"content-type": "application/json", "location": "/api/v1/me"}),
    "redirect-308": httpx2.Response(308, content=b"{}", headers={"content-type": "application/json", "location": "https://evil.example.com/"}),
    "not-modified": httpx2.Response(304, content=b"", headers={"content-type": "application/json", "location": "/x"}),
    "too-large": httpx2.Response(200, content=b"x" * (forward.MAX_RESPONSE_BYTES + 1), headers={"content-type": "application/json"}),
}


@pytest.mark.parametrize("answer", BAD_ANSWERS.values(), ids=BAD_ANSWERS.keys())
def test_unusable_answers_are_502(idp: FakeIdp, clock: FakeClock, answer: httpx2.Response) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return answer

    with build_stack(idp, clock, transport=httpx2.MockTransport(handler)) as stack:
        response = stack.client.get("/api/managed/me")
        assert response.status_code == 502 and code_of(response) == "control_plane_bad_response"
        assert "evil.example.com" not in response.text and "location" not in response.headers and "<h1>" not in response.text
        assert len(seen) == 1, "a redirect is not followed"
        assert stack.plane._in_flight == 0 and stack.session.in_flight == 0  # noqa: SLF001
        assert stack.ended == []


def test_a_response_of_exactly_8_mib_is_accepted(idp: FakeIdp, clock: FakeClock) -> None:
    body = b'{"a":"' + b"x" * (forward.MAX_RESPONSE_BYTES - 8) + b'"}'
    assert len(body) == forward.MAX_RESPONSE_BYTES
    with build_stack(idp, clock, transport=httpx2.MockTransport(mock_answer(httpx2.Response(200, content=body, headers={"content-type": "application/json"})))) as stack:
        response = stack.client.get("/api/managed/me")
        assert response.status_code == 200 and len(response.content) == forward.MAX_RESPONSE_BYTES


def test_a_streamed_response_is_cut_at_the_cap_without_reading_it_all(idp: FakeIdp, clock: FakeClock) -> None:
    consumed = 0

    class Endless(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal consumed
            for _ in range(256):  # no Content-Length: only counting while streaming can stop it
                consumed += 1
                yield b"x" * (1024 * 1024)

    answer = httpx2.Response(200, stream=Endless(), headers={"content-type": "application/json"})
    with build_stack(idp, clock, transport=httpx2.MockTransport(mock_answer(answer))) as stack:
        response = stack.client.get("/api/managed/me")
        assert response.status_code == 502 and code_of(response) == "control_plane_bad_response"
    assert consumed <= 10


def test_a_content_length_over_the_cap_is_refused_before_reading(idp: FakeIdp, clock: FakeClock) -> None:
    consumed = 0

    class Big(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal consumed
            consumed += 1
            yield b"{}"

    answer = httpx2.Response(200, stream=Big(), headers={"content-type": "application/json", "content-length": str(forward.MAX_RESPONSE_BYTES + 1)})
    with build_stack(idp, clock, transport=httpx2.MockTransport(mock_answer(answer))) as stack:
        assert stack.client.get("/api/managed/me").status_code == 502
    assert consumed == 0


FAILURES = [
    (httpx2.ConnectError("refused to 10.0.0.9"), 502, "control_plane_unreachable"),
    (httpx2.ReadError("reset by peer 10.0.0.9"), 502, "control_plane_unreachable"),
    (httpx2.RemoteProtocolError("garbage 10.0.0.9"), 502, "control_plane_unreachable"),
    (httpx2.ProxyError("proxy 10.0.0.9"), 502, "control_plane_unreachable"),
    (OSError("tls handshake failure 10.0.0.9"), 502, "control_plane_unreachable"),
    (httpx2.ReadTimeout("slow 10.0.0.9"), 504, "control_plane_timeout"),
    (httpx2.ConnectTimeout("slow 10.0.0.9"), 504, "control_plane_timeout"),
    (httpx2.PoolTimeout("slow 10.0.0.9"), 504, "control_plane_timeout"),
    (TimeoutError("slow 10.0.0.9"), 504, "control_plane_timeout"),
]


@pytest.mark.parametrize("error, status, code", FAILURES, ids=[type(e).__name__ + str(i) for i, (e, _, _) in enumerate(FAILURES)])
def test_unreachable_and_timeout_are_distinguished(
    idp: FakeIdp, clock: FakeClock, error: Exception, status: int, code: str, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise error

    with build_stack(idp, clock, transport=httpx2.MockTransport(refuse)) as stack:
        response = stack.client.get("/api/managed/me")
        assert response.status_code == status and code_of(response) == code
        assert "10.0.0.9" not in response.text and "refused" not in response.text and "slow" not in response.text
        logged = capsys.readouterr().err
        assert "10.0.0.9" not in logged and "control.internal" not in logged and "?" not in logged.split('"event":"control_plane_error"')[-1].split("}")[0]
        if status == 502:  # a transport failure is logged by class only; a timeout is its own, expected answer
            line = next(json.loads(x) for x in logged.splitlines() if '"control_plane_error"' in x)
            assert line["reason"] == type(error).__name__ and line["level"] == "warn" and line["request_id"]
        else:
            assert "control_plane_error" not in logged
        assert stack.plane._in_flight == 0 and stack.session.in_flight == 0 and stack.ended == []  # noqa: SLF001


def test_a_mutation_that_cannot_reach_the_control_plane_is_not_retried(idp: FakeIdp, clock: FakeClock) -> None:
    seen: list[str] = []

    def refuse(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.method)
        raise httpx2.ConnectError("refused")

    with build_stack(idp, clock, routes=ALLOW_LIST, transport=httpx2.MockTransport(refuse)) as stack:
        assert stack.client.put(f"/api/managed/sets/{SET}/draft", content=b"{}", headers=HEADERS).status_code == 502
        assert stack.client.get("/api/managed/me").status_code == 502
    assert seen == ["PUT", "GET"]


def test_a_control_plane_that_never_answers_ends_in_504_at_the_routes_deadline(idp: FakeIdp, clock: FakeClock) -> None:
    async def never(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(LATE)  # cut off at 50 ms; without the deadline this late answer is what the user gets
        return httpx2.Response(200, json={"answered": "too late"})

    with build_stack(idp, clock, routes=(SLOW_GET, SLOW_PUT), transport=httpx2.MockTransport(never)) as stack:
        for method, extra in (("GET", {}), ("PUT", {"content": b"{}", "headers": HEADERS})):
            started = time.monotonic()
            response = stack.client.request(method, "/api/managed/slow", **extra)
            assert time.monotonic() - started < LATE / 2, "the answer came only after the late peer: no deadline"
            assert response.status_code == 504 and code_of(response) == "control_plane_timeout"
        assert stack.plane._in_flight == 0 and stack.session.in_flight == 0  # noqa: SLF001


def test_a_control_plane_that_drips_its_answer_is_cut_by_the_overall_deadline(idp: FakeIdp, clock: FakeClock) -> None:
    """Every read is quicker than the 50 ms deadline, the whole answer is not: the per-read timeouts of the
    HTTP client alone would let it run for ever."""

    class Drip(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"{"
            for _ in range(100):
                await asyncio.sleep(0.01)
                yield b" "
            yield b"}"

    answer = httpx2.Response(200, stream=Drip(), headers={"content-type": "application/json"})
    with build_stack(idp, clock, routes=(SLOW_GET,), transport=httpx2.MockTransport(mock_answer(answer))) as stack:
        response = stack.client.get("/api/managed/slow")
        assert response.status_code == 504 and code_of(response) == "control_plane_timeout"


def test_a_204_has_no_body(stack: Stack) -> None:
    stack.cp.on("PUT", f"/api/v1/deployment-sets/{SET}/draft", 204, b"", {"ETag": '"9"'})
    response = stack.client.put(f"/api/managed/sets/{SET}/draft", content=b"{}", headers={**HEADERS, "If-Match": '"8"'})
    assert response.status_code == 204 and response.content == b"" and response.headers["etag"] == '"9"'


def test_nothing_secret_reaches_a_log_or_a_response(stack: Stack, capsys: pytest.CaptureFixture[str]) -> None:
    credentials = [stack.session.access_token, stack.session.refresh_token or "", stack.session.csrf_token, stack.session.id]
    assert all(credentials)
    stack.cp.on("PUT", f"/api/v1/deployment-sets/{SET}/draft", 400, {"code": "request_invalid", "status": 400, "title": "t"})
    stack.cp.accepted_token = None
    seen = [
        stack.client.get("/api/managed/me", headers={"Cookie": "__Host-zaaf_session=cookie-canary"}),
        stack.client.put(f"/api/managed/sets/{SET}/draft", content=b'{"body":"body-canary"}', headers=HEADERS),
        stack.client.get("/api/managed/sets/not-a-uuid?x=query-canary"),
        stack.client.get("/api/managed/audit?action=query-canary%0a"),
    ]
    stack.cp.accepted_token = "nobody"  # a 401 path: the session ends and the log says so
    seen.append(stack.client.get("/api/managed/me"))
    shown = "".join(r.text + str(dict(r.headers)) for r in seen) + capsys.readouterr().err
    for secret in (*credentials, "cookie-canary", "body-canary", "query-canary"):
        assert secret not in shown, "a credential, a cookie or a body reached a log or a response"
    assert "Bearer" not in shown


# --- tokens: refresh, 401 handling, the IdP down -----------------------------------------------------


def test_a_token_near_expiry_is_refreshed_once_for_concurrent_requests(stack: Stack) -> None:
    old, id_token = stack.session.access_token, stack.session.id_token
    stack.clock.advance(3600 - 30)  # 30 s left: inside the 60 s window

    async def run() -> list[int]:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=stack.app), base_url=ORIGIN) as client:
            return [r.status_code for r in await asyncio.gather(*(client.get("/api/managed/me") for _ in range(5)))]

    assert asyncio.run(run()) == [200] * 5
    assert refresh_grants(stack.idp) == 1
    assert stack.session.access_token != old and stack.session.id_token == id_token  # a refresh never replaces the verified ID token
    assert {call.headers["authorization"] for call in stack.cp.calls} == {f"Bearer {stack.session.access_token}"}


def test_a_token_with_time_left_is_not_refreshed(stack: Stack) -> None:
    stack.clock.advance(3600 - 61)
    assert stack.client.get("/api/managed/me").status_code == 200 and refresh_grants(stack.idp) == 0
    stack.clock.advance(2)
    assert stack.client.get("/api/managed/me").status_code == 200 and refresh_grants(stack.idp) == 1


def test_a_refresh_the_idp_rejects_ends_the_session(stack: Stack) -> None:
    stack.idp.fail_refresh = True
    stack.clock.advance(3600 - 30)
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 401 and code_of(response) == "session_expired"
    assert stack.ended == [stack.session.id] and stack.cp.calls == []


def test_idp_down_keeps_a_still_valid_token_working(stack: Stack) -> None:
    stack.idp.available = False
    stack.clock.advance(3600 - 30)
    assert stack.client.get("/api/managed/me").status_code == 200  # 30 s of access left
    assert stack.ended == [] and stack.cp.calls[0].headers["authorization"] == f"Bearer {stack.session.access_token}"


def test_idp_down_with_an_expired_token_is_503_and_the_session_stays(stack: Stack) -> None:
    stack.idp.available = False
    stack.clock.advance(3600 + 1)
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 503 and code_of(response) == "idp_unavailable" and response.headers["retry-after"] == "5"
    assert stack.ended == [] and stack.cp.calls == []
    stack.idp.available = True
    stack.clock.advance(forward.IDP_RETRY_SECONDS + 1)
    assert stack.client.get("/api/managed/me").status_code == 200  # the IdP is back: the same session carries on
    assert refresh_grants(stack.idp) == 1 and stack.ended == []


def test_a_down_idp_is_asked_once_for_a_burst_of_requests(stack: Stack) -> None:
    stack.idp.available = False
    stack.clock.advance(3600 + 1)
    before = stack.idp.requests["/token"]

    async def run() -> list[int]:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=stack.app), base_url=ORIGIN) as client:
            return [r.status_code for r in await asyncio.gather(*(client.get("/api/managed/me") for _ in range(5)))]

    assert asyncio.run(run()) == [503] * 5
    assert stack.idp.requests["/token"] - before == 1


def test_a_session_without_a_refresh_token_lives_until_its_access_token_ends(stack: Stack) -> None:
    stack.session.refresh_token = None
    stack.clock.advance(3600 - 30)
    assert stack.client.get("/api/managed/me").status_code == 200 and stack.ended == []
    stack.clock.advance(31)
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 401 and code_of(response) == "session_expired" and stack.ended == [stack.session.id]
    assert refresh_grants(stack.idp) == 0


def test_a_control_plane_401_on_a_get_refreshes_and_retries_once(stack: Stack) -> None:
    first = stack.session.access_token

    def flaky(call: Call) -> tuple[int, Any, dict[str, str]]:
        if len(stack.cp.calls) == 1:
            return 401, {"code": "invalid_token", "status": 401, "title": "The access token is not valid."}, {"WWW-Authenticate": "Bearer"}
        return 200, {"ok": True}, {}

    stack.cp.on_call("GET", "/api/v1/me", flaky)
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 200 and response.json() == {"ok": True} and "www-authenticate" not in response.headers
    assert [c.headers["authorization"] for c in stack.cp.calls] == [f"Bearer {first}", f"Bearer {stack.session.access_token}"]
    assert stack.session.access_token != first and refresh_grants(stack.idp) == 1 and stack.ended == []


@pytest.mark.parametrize("code", ["authentication_required", "invalid_token"])
def test_both_session_ending_codes_trigger_the_retry(stack: Stack, code: str) -> None:
    stack.cp.on_call("GET", "/api/v1/me", lambda call: (401, {"code": code, "status": 401}, {}) if len(stack.cp.calls) == 1 else (200, {}, {}))
    assert stack.client.get("/api/managed/me").status_code == 200 and len(stack.cp.calls) == 2


def test_a_401_with_another_code_is_passed_on_without_refresh_or_retry(stack: Stack) -> None:
    stack.cp.on("GET", "/api/v1/me", 401, {"code": "something_else", "status": 401, "title": "t"}, {"WWW-Authenticate": "Bearer"})
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 401 and code_of(response) == "something_else" and "www-authenticate" not in response.headers
    assert len(stack.cp.calls) == 1 and refresh_grants(stack.idp) == 0 and stack.ended == []


def test_concurrent_401s_share_one_refresh(stack: Stack) -> None:
    first = stack.session.access_token
    stack.cp.on_call("GET", "/api/v1/me", lambda call: (401, {"code": "invalid_token", "status": 401}, {}) if call.headers["authorization"] == f"Bearer {first}" else (200, {}, {}))

    async def run() -> list[int]:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=stack.app), base_url=ORIGIN) as client:
            return [r.status_code for r in await asyncio.gather(*(client.get("/api/managed/me") for _ in range(4)))]

    assert asyncio.run(run()) == [200] * 4
    assert refresh_grants(stack.idp) == 1 and stack.ended == []


def test_a_persistent_401_ends_the_session(stack: Stack) -> None:
    stack.cp.accepted_token = "nobody"
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 401 and code_of(response) == "session_expired" and "www-authenticate" not in response.headers
    assert len(stack.cp.calls) == 2 and stack.ended == [stack.session.id] and stack.sessions.get(stack.session.id) is None


def test_a_401_whose_refresh_the_idp_rejects_ends_the_session(stack: Stack) -> None:
    stack.cp.accepted_token = "nobody"
    stack.idp.fail_refresh = True
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 401 and code_of(response) == "session_expired"
    assert len(stack.cp.calls) == 1 and stack.ended == [stack.session.id]


def test_a_401_while_the_idp_is_down_is_503_and_keeps_the_session(stack: Stack) -> None:
    stack.cp.accepted_token = "nobody"
    stack.idp.available = False
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 503 and code_of(response) == "idp_unavailable"
    assert len(stack.cp.calls) == 1 and stack.ended == []


def test_a_mutation_is_never_retried_after_a_401(stack: Stack) -> None:
    stack.cp.accepted_token = "nobody"
    response = stack.client.put(f"/api/managed/sets/{SET}/draft", content=b"{}", headers={**HEADERS, "If-Match": '"1"'})
    assert response.status_code == 401 and code_of(response) == "session_expired"
    assert len(stack.cp.calls) == 1 and stack.ended == [stack.session.id]


def test_a_mutation_401_with_the_idp_down_is_503_and_keeps_the_session(stack: Stack) -> None:
    stack.cp.accepted_token = "nobody"
    stack.idp.available = False
    response = stack.client.put(f"/api/managed/sets/{SET}/draft", content=b"{}", headers=HEADERS)
    assert response.status_code == 503 and code_of(response) == "idp_unavailable"
    assert len(stack.cp.calls) == 1 and stack.ended == []


# --- concurrency -------------------------------------------------------------------------------------


def test_at_most_six_calls_per_session_are_in_flight(stack: Stack) -> None:
    stack.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    replies = asyncio.run(burst(stack, 8, inside=6))
    assert sorted(r.status_code for r in replies) == [200] * 6 + [429] * 2
    busy = next(r for r in replies if r.status_code == 429)
    assert code_of(busy) == "console_busy" and busy.headers["retry-after"] == "1"
    assert len(stack.cp.calls) == 6, "a refused call never reaches the control plane"
    assert stack.session.in_flight == 0 and stack.plane._in_flight == 0  # noqa: SLF001
    assert stack.client.get("/api/managed/me").status_code == 200, "the slots are free again"


def test_the_limit_is_per_session(stack: Stack) -> None:
    stack.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    replies = asyncio.run(burst(stack, 12, inside=12, headers=lambda i: {"X-Test-Session": "2"} if i % 2 else {}))
    assert [r.status_code for r in replies] == [200] * 12  # six for each of the two sessions


def test_the_global_limit_applies_across_sessions(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forward, "GLOBAL_LIMIT", 3)
    stack.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    # four requests of one session and four of the other: neither session reaches six, together they pass three
    replies = asyncio.run(burst(stack, 8, inside=3, headers=lambda i: {"X-Test-Session": "2"} if i % 2 else {}))
    assert sorted(r.status_code for r in replies) == [200] * 3 + [429] * 5
    assert all(code_of(r) == "console_busy" and r.headers["retry-after"] == "1" for r in replies if r.status_code == 429)
    assert stack.plane._in_flight == 0  # noqa: SLF001


def test_a_failed_call_gives_its_slot_back(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forward, "PER_SESSION_LIMIT", 2)
    stack.cp.on("GET", "/api/v1/me", 500, {"code": "internal", "status": 500})
    for _ in range(5):
        assert stack.client.get("/api/managed/me").status_code == 500
    stack.cp.on("GET", "/api/v1/me", 200, {})
    assert stack.client.get("/api/managed/me").status_code == 200 and stack.session.in_flight == 0


def test_refused_requests_do_not_take_a_slot(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forward, "PER_SESSION_LIMIT", 1)
    for _ in range(5):
        assert stack.client.get("/api/managed/nothing").status_code == 404
        assert stack.client.get("/api/managed/me?x=1").status_code == 400
    assert stack.client.get("/api/managed/me").status_code == 200


# --- reachability (health) ---------------------------------------------------------------------------


def test_reachable_asks_the_health_endpoint_without_a_token(stack: Stack) -> None:
    stack.cp.on("GET", "/health/live", 200, {"status": "live"})
    assert asyncio.run(stack.plane.reachable()) is True
    (call,) = stack.cp.calls
    assert call.path == "/health/live" and "authorization" not in call.headers and stack.plane._in_flight == 0  # noqa: SLF001


@pytest.mark.parametrize("status", [500, 503, 404, 302])
def test_a_control_plane_that_does_not_answer_live_is_not_reachable(stack: Stack, status: int) -> None:
    stack.cp.on("GET", "/health/live", status, {})
    assert asyncio.run(stack.plane.reachable()) is False


def test_a_burst_of_probes_makes_one_call(stack: Stack) -> None:
    """The readiness URL is public: however many ask at once, the control plane (and the shared pool) sees one probe."""
    stack.cp.on("GET", "/health/live", 200, {"status": "live"})

    async def run() -> list[bool]:
        stack.cp.gate = asyncio.Event()
        tasks = [asyncio.create_task(stack.plane.reachable()) for _ in range(20)]
        for _ in range(200_000):
            if stack.cp.entered >= 1:
                break
            await asyncio.sleep(0)
        else:
            raise AssertionError("the probe never started")
        for _ in range(100):  # a second probe, if one were started, would have arrived by now
            await asyncio.sleep(0)
        stack.cp.gate.set()
        return list(await asyncio.gather(*tasks))

    assert asyncio.run(run()) == [True] * 20
    assert len(stack.cp.calls) == 1


def test_the_probe_result_is_kept_for_three_seconds_failures_included(stack: Stack) -> None:
    stack.cp.on("GET", "/health/live", 500, {})
    assert asyncio.run(stack.plane.reachable()) is False
    stack.cp.on("GET", "/health/live", 200, {"status": "live"})
    stack.clock.advance(2.9)
    assert asyncio.run(stack.plane.reachable()) is False and len(stack.cp.calls) == 1  # still the old answer, no new call
    stack.clock.advance(0.1)
    assert asyncio.run(stack.plane.reachable()) is True and len(stack.cp.calls) == 2
    stack.clock.advance(-10)  # a clock that steps back never serves a stale answer for long
    assert asyncio.run(stack.plane.reachable()) is True and len(stack.cp.calls) == 3


def test_a_waiter_that_gives_up_does_not_stop_the_probe_for_the_others(stack: Stack) -> None:
    stack.cp.on("GET", "/health/live", 200, {"status": "live"})

    async def run() -> tuple[bool, bool]:
        stack.cp.gate = asyncio.Event()
        first = asyncio.create_task(stack.plane.reachable())
        second = asyncio.create_task(stack.plane.reachable())
        while stack.cp.entered < 1:
            await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        assert first.cancelled()
        stack.cp.gate.set()
        return await second, first.cancelled()

    assert asyncio.run(run()) == (True, True)
    assert len(stack.cp.calls) == 1


def test_reachable_is_false_when_the_connection_fails_or_hangs(idp: FakeIdp, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused")

    async def hang(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(LATE)  # a missing probe deadline would find the control plane "reachable" after LATE
        return httpx2.Response(200, json={})

    monkeypatch.setattr(forward, "REACHABLE_TIMEOUT_SECONDS", 0.05)
    for handler in (refuse, hang):
        with build_stack(idp, clock, transport=httpx2.MockTransport(handler)) as stack:
            assert asyncio.run(stack.plane.reachable()) is False


# --- the mutating routes, exercised as the real routes ---------------------------

WRITE_ROUTES = [
    ("POST", "/sets", "/api/v1/deployment-sets", {"name": "search"}),
    ("PUT", f"/sets/{SET}/draft", f"/api/v1/deployment-sets/{SET}/draft", {"document": {"kind": "GatewayConfig"}}),
    ("POST", f"/sets/{SET}/draft/validate", f"/api/v1/deployment-sets/{SET}/draft/validate", {}),
    ("POST", f"/sets/{SET}/publish", f"/api/v1/deployment-sets/{SET}/publish", {"draft_version": 4}),
    ("POST", f"/sets/{SET}/rollback", f"/api/v1/deployment-sets/{SET}/rollback", {"generation": 2, "reset_draft": False, "draft_version": None}),
    ("POST", f"/sets/{SET}/rollouts/{ROLLOUT}/halt", f"/api/v1/deployment-sets/{SET}/rollouts/{ROLLOUT}/halt", {}),
    ("POST", f"/sets/{SET}/rollouts/{ROLLOUT}/promote", f"/api/v1/deployment-sets/{SET}/rollouts/{ROLLOUT}/promote", {}),
    ("PUT", f"/sets/{SET}/policy", f"/api/v1/deployment-sets/{SET}/policy", {"canary_soak_seconds": 600, "max_stale_seconds": None}),
]


@pytest.mark.parametrize("method, browser, target, body", WRITE_ROUTES)
def test_write_mutations_forward_body_and_if_match_and_nothing_else(stack: Stack, method: str, browser: str, target: str, body: dict) -> None:
    stack.cp.on_call(method, target, lambda call: (201 if method == "POST" else 200, {"echo": call.json()}, {"ETag": '"6"', "Location": "/x", "Set-Cookie": "a=1"}))
    response = stack.client.request(
        method, "/api/managed" + browser, content=json.dumps(body),
        headers={**HEADERS, "If-Match": '"5"', "Cookie": "c=1", "X-Evil": "1", "Idempotency-Key": "k", "Authorization": "browser-value"},
    )
    assert response.status_code == (201 if method == "POST" else 200) and response.json() == {"echo": body}
    assert response.headers["etag"] == '"6"' and "location" not in response.headers and "set-cookie" not in response.headers
    (call,) = stack.cp.calls
    assert (call.method, call.path, call.query) == (method, target, "")
    assert call.headers["authorization"] == f"Bearer {stack.session.access_token}"
    assert call.headers["if-match"] == '"5"' and call.headers["content-type"] == "application/json"
    assert call.headers.keys() <= FORWARDED_BY_HTTP_CLIENT | {"if-match", "content-type", "content-length"}
    assert call.json() == body


def test_the_draft_is_read_with_the_users_token_and_its_etag_comes_back(stack: Stack) -> None:
    target = f"/api/v1/deployment-sets/{SET}/draft"
    stack.cp.on("GET", target, 200, {"version": 4, "document": None, "validation": None}, {"ETag": '"4"'})
    response = stack.client.get(f"/api/managed/sets/{SET}/draft")
    assert response.status_code == 200 and response.headers["etag"] == '"4"' and response.json()["document"] is None
    (call,) = stack.cp.calls
    assert call.method == "GET" and call.body == b"" and "if-match" not in call.headers


@pytest.mark.parametrize("method, browser, target, body", WRITE_ROUTES)
def test_write_problems_keep_status_code_and_etag(stack: Stack, method: str, browser: str, target: str, body: dict) -> None:
    stack.cp.on(method, target, 412, {"code": "version_conflict", "status": 412, "title": "The draft changed.", "request_id": "cp-req-9"}, {"ETag": '"7"'})
    response = stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers={**HEADERS, "If-Match": '"5"'})
    assert response.status_code == 412 and response.json()["code"] == "version_conflict" and response.json()["request_id"] == "cp-req-9"
    assert response.headers["etag"] == '"7"' and response.headers["content-type"] == "application/problem+json"


@pytest.mark.parametrize("method, browser, body", [(m, b, body) for m, b, _, body in WRITE_ROUTES])
def test_write_mutations_are_never_retried_after_a_401(stack: Stack, method: str, browser: str, body: dict) -> None:
    stack.cp.accepted_token = "some-other-token"  # every call answers 401 invalid_token
    response = stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers={**HEADERS, "If-Match": '"5"'})
    assert response.status_code == 401 and response.json()["code"] == "session_expired"
    assert len(stack.cp.calls) == 1  # one attempt, no replay of a write


@pytest.mark.parametrize("method, browser, body", [(m, b, body) for m, b, _, body in WRITE_ROUTES])
def test_a_write_mutation_the_control_plane_never_answers_is_504_and_is_not_repeated(idp: FakeIdp, clock: FakeClock, method: str, browser: str, body: dict) -> None:
    """The outcome of such a write is unknown to the browser; the console says only that nothing came back, and never asks again."""
    seen: list[str] = []

    async def never(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.method)
        await asyncio.sleep(LATE)
        return httpx2.Response(200, json={})

    fast = tuple(replace(route, timeout=0.05) if route.method != "GET" else route for route in ALLOW_LIST)
    with build_stack(idp, clock, routes=fast, transport=httpx2.MockTransport(never)) as built:
        response = built.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers={**HEADERS, "If-Match": '"5"'})
        assert response.status_code == 504 and code_of(response) == "control_plane_timeout"
    assert seen == [method]


@pytest.mark.parametrize("method, browser, body", [(m, b, body) for m, b, _, body in WRITE_ROUTES])
def test_write_mutations_need_a_json_body_within_the_cap(stack: Stack, method: str, browser: str, body: dict) -> None:
    refused = stack.client.request(method, "/api/managed" + browser, content=b"x", headers={**HEADERS, "Content-Type": "text/plain"})
    assert refused.status_code == 415 and refused.json()["code"] == "request_invalid"
    big = stack.client.request(method, "/api/managed" + browser, content=b'{"document":"' + b"x" * (4 * 1024 * 1024) + b'"}', headers=HEADERS)
    assert big.status_code == 413 and big.json()["code"] == "request_invalid"
    assert stack.cp.calls == []


@pytest.mark.parametrize("path", ["/sets/not-a-uuid/draft", "/sets/not-a-uuid/draft/validate", "/sets/not-a-uuid/publish", f"/sets/{SET}/draft/", f"/sets/{SET}/publish/", f"/sets/{SET}/draft/validate/x",
                                  f"/sets/{SET}/rollouts/not-a-uuid/halt", f"/sets/{SET}/rollouts/not-a-uuid/promote", "/sets/not-a-uuid/rollback", "/sets/not-a-uuid/policy"])
@pytest.mark.parametrize("method", ["GET", "PUT", "POST", "DELETE", "PATCH"])
def test_malformed_write_paths_are_404_and_never_reach_the_control_plane(stack: Stack, path: str, method: str) -> None:
    response = stack.client.request(method, "/api/managed" + path, content=b"{}", headers=HEADERS)
    assert response.status_code == 404 and response.json()["code"] == "not_found"
    assert stack.cp.calls == []


@pytest.mark.parametrize("method, path", [("DELETE", f"/sets/{SET}/draft"), ("GET", f"/sets/{SET}/publish"), ("PUT", f"/sets/{SET}/publish"),
                                          ("GET", f"/sets/{SET}/draft/validate"), ("PUT", "/sets"), ("DELETE", "/sets"), ("POST", f"/sets/{SET}"),
                                          ("GET", f"/sets/{SET}/rollback"), ("PUT", f"/sets/{SET}/rollback"), ("GET", f"/sets/{SET}/rollouts/{ROLLOUT}/halt"),
                                          ("DELETE", f"/sets/{SET}/policy"), ("POST", f"/sets/{SET}/policy")])
def test_the_other_methods_of_the_write_paths_are_404(stack: Stack, method: str, path: str) -> None:
    response = stack.client.request(method, "/api/managed" + path, content=b"{}", headers=HEADERS)
    assert response.status_code == 404 and stack.cp.calls == []


@pytest.mark.parametrize("query", ["limit=5", "x=1", "before=1"])
def test_the_write_routes_take_no_query(stack: Stack, query: str) -> None:
    for method, browser, _, body in WRITE_ROUTES:
        response = stack.client.request(method, f"/api/managed{browser}?{query}", content=json.dumps(body), headers=HEADERS)
        assert response.status_code == 400 and response.json()["code"] == "request_invalid"
    assert stack.cp.calls == []


# --- the publish body guard and the step-up check ------------------------------------------------------------------


@pytest.mark.parametrize("body", [{"draft_version": 0}, {"draft_version": 7}, {"draft_version": 2**62}])
def test_publish_forwards_a_body_that_is_only_the_reviewed_draft_version(stack: Stack, body: dict) -> None:
    stack.cp.on("POST", f"/api/v1/deployment-sets/{SET}/publish", 201, {"generation": 5})
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=json.dumps(body), headers={**HEADERS, "If-Match": '"4"'})
    assert response.status_code == 201 and stack.cp.calls[0].json() == body


@pytest.mark.parametrize("raw", [
    b'{"draft_version": -1}', b'{"draft_version": 1.5}', b'{"draft_version": "1"}', b'{"draft_version": true}', b'{"draft_version": null}',
    b"{}", b'{"draft_version": 1, "extra": 1}', b"[]", b'"x"', b"3", b"null",
    b'{"draft_version": 1, "Rollout": {}}',  # a different key from `rollout`: not a body the control plane takes
])
def test_publish_refuses_a_body_that_is_not_exactly_the_draft_version(stack: Stack, raw: bytes) -> None:
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=raw, headers={**HEADERS, "If-Match": '"4"'})
    assert response.status_code == 422 and response.json()["code"] == "request_invalid"
    assert stack.cp.calls == []


@pytest.mark.parametrize("raw", [
    b"", b"{", b"\xff\xfe{}", b'{"draft_version": NaN}', b'{"draft_version": 1}{"x": 1}',
    # a repeated key: the console and the control plane could read different values, so the bytes are never forwarded
    b'{"draft_version": 1, "draft_version": 2}', b'{"draft_version": 2, "draft_version": 1}', b'{"draft_version": 1, "draft_version": 1}',
    b'{"draft_version": 1, "extra": {"a": 1, "a": 2}}',
])
def test_publish_refuses_a_body_that_is_not_one_json_document(stack: Stack, raw: bytes) -> None:
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=raw, headers={**HEADERS, "If-Match": '"4"'})
    assert response.status_code == 400 and response.json()["code"] == "request_invalid"
    assert stack.cp.calls == []


SENSITIVE = [
    ("POST", f"/sets/{SET}/rollback", f"/api/v1/deployment-sets/{SET}/rollback", {"generation": 2, "reset_draft": False, "draft_version": None}),
    ("POST", f"/sets/{SET}/rollouts/{ROLLOUT}/promote", f"/api/v1/deployment-sets/{SET}/rollouts/{ROLLOUT}/promote", {}),
    ("PUT", f"/sets/{SET}/policy", f"/api/v1/deployment-sets/{SET}/policy", {"canary_soak_seconds": 600, "max_stale_seconds": None}),
    ("POST", f"/sets/{SET}/publish", f"/api/v1/deployment-sets/{SET}/publish", {"draft_version": 4, "rollout": {"mode": "immediate"}}),
]
STEP_UP_HEADERS = {**HEADERS, "If-Match": '"5"'}


@pytest.mark.parametrize("method, browser, target, body", SENSITIVE)
def test_a_sensitive_request_is_forwarded_while_the_step_up_is_fresh(stack: Stack, method: str, browser: str, target: str, body: dict) -> None:
    stack.cp.on(method, target, 200, {"ok": True})
    stack.clock.advance(600)  # the window is inclusive
    response = stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers=STEP_UP_HEADERS)
    assert response.status_code == 200 and stack.cp.calls[0].json() == body


@pytest.mark.parametrize("method, browser, target, body", SENSITIVE)
def test_a_sensitive_request_after_the_window_is_refused_and_never_reaches_the_control_plane(stack: Stack, method: str, browser: str, target: str, body: dict) -> None:
    stack.clock.advance(601)
    response = stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers=STEP_UP_HEADERS)
    assert response.status_code == 403 and code_of(response) == "step_up_required"
    assert stack.cp.calls == []
    assert stack.session.in_flight == 0 and stack.plane._in_flight == 0  # noqa: SLF001 - the refusal gave its slot back
    assert stack.ended == []  # the session is not ended by it


@pytest.mark.parametrize("method, browser, target, body", SENSITIVE)
def test_a_session_that_never_stepped_up_is_refused(stack: Stack, method: str, browser: str, target: str, body: dict) -> None:
    stack.session.stepped_up_at = 0.0  # signed in on a reused single sign-on session
    response = stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers=STEP_UP_HEADERS)
    assert response.status_code == 403 and code_of(response) == "step_up_required" and stack.cp.calls == []


@pytest.mark.parametrize("method, browser, target, body", SENSITIVE)
def test_a_new_step_up_makes_the_same_request_pass(stack: Stack, method: str, browser: str, target: str, body: dict) -> None:
    stack.cp.on(method, target, 200, {"ok": True})
    stack.clock.advance(601)
    assert stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers=STEP_UP_HEADERS).status_code == 403
    stack.session.stepped_up_at = stack.clock()
    assert stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers=STEP_UP_HEADERS).status_code == 200


@pytest.mark.parametrize("method, browser, target, body", SENSITIVE)
def test_the_step_up_check_can_be_switched_off(idp: FakeIdp, clock: FakeClock, method: str, browser: str, target: str, body: dict) -> None:
    with build_stack(idp, clock, step_up={"enabled": False}) as built:
        built.cp.on(method, target, 200, {"ok": True})
        clock.advance(700)  # past the 600 s window, well inside the session and access-token limits
        assert built.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers=STEP_UP_HEADERS).status_code == 200


def test_the_window_is_the_configured_one(idp: FakeIdp, clock: FakeClock) -> None:
    with build_stack(idp, clock, step_up={"window_seconds": 60}) as built:
        built.cp.on("PUT", f"/api/v1/deployment-sets/{SET}/policy", 200, {"ok": True})
        body = json.dumps({"canary_soak_seconds": 0, "max_stale_seconds": None})
        clock.advance(61)
        assert built.client.put(f"/api/managed/sets/{SET}/policy", content=body, headers=STEP_UP_HEADERS).status_code == 403


def test_halt_needs_no_step_up(stack: Stack) -> None:
    target = f"/api/v1/deployment-sets/{SET}/rollouts/{ROLLOUT}/halt"
    stack.cp.on("POST", target, 200, {"state": "halted"})
    stack.clock.advance(700)  # past the 600 s window, well inside the session and access-token limits
    assert stack.client.post(f"/api/managed/sets/{SET}/rollouts/{ROLLOUT}/halt", content=b"{}", headers=STEP_UP_HEADERS).status_code == 200


@pytest.mark.parametrize("body", [{"draft_version": 4}, {"draft_version": 4, "rollout": {"mode": "canary"}}])
def test_a_canary_publish_needs_no_step_up_with_or_without_the_explicit_mode(stack: Stack, body: dict) -> None:
    stack.cp.on("POST", f"/api/v1/deployment-sets/{SET}/publish", 201, {"generation": 6})
    stack.clock.advance(700)  # past the 600 s window, well inside the session and access-token limits
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=json.dumps(body), headers=STEP_UP_HEADERS)
    assert response.status_code == 201 and stack.cp.calls[0].json() == body


def test_an_immediate_publish_by_a_role_that_is_too_low_shows_the_control_planes_403_when_the_step_up_is_fresh(stack: Stack) -> None:
    stack.cp.on("POST", f"/api/v1/deployment-sets/{SET}/publish", 403, {"code": "forbidden", "status": 403, "required_role": "admin", "title": "x"})
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=b'{"draft_version": 4, "rollout": {"mode": "immediate"}}', headers=STEP_UP_HEADERS)
    assert response.status_code == 403 and code_of(response) == "forbidden" and response.json()["required_role"] == "admin"


@pytest.mark.parametrize("raw, status", [
    (b'{"draft_version": 1, "rollout": null}', 422), (b'{"draft_version": 1, "rollout": []}', 422),
    (b'{"draft_version": 1, "rollout": {}}', 422), (b'{"draft_version": 1, "rollout": {"mode": "fast"}}', 422),
    (b'{"draft_version": 1, "rollout": {"mode": "immediate", "extra": 1}}', 422), (b'{"draft_version": 1, "rollout": {"mode": 1}}', 422),
    (b'{"rollout": {"mode": "immediate"}}', 422), (b'{"draft_version": 1, "roll\\u006fut": {}}', 422),
    (b'{"draft_version": 1, "rollout": {"mode": "canary"}, "rollout": {"mode": "immediate"}}', 400),
    (b'{"draft_version": 1, "draft_version": 2, "rollout": {}}', 400),
    (b'{"draft_version": 1, "rollout": {"mode": "canary", "mode": "immediate"}}', 400),
    (b'{"draft_version": 1, "rollout": {"mode": "IMMEDIATE"}}', 422), (b'{"draft_version": 1, "rollout": {"mode": "Canary"}}', 422),
    (b'{"draft_version": 1, "rollout": {"mode": " immediate"}}', 422), (b'{"draft_version": 1, "rollout": {"mode": "immediate\\n"}}', 422),
    (b'{"draft_version": 1, "rollout": {"mode": ["immediate"]}}', 422), (b'{"draft_version": 1, "rollout": {"mode": null}}', 422),
])
def test_publish_checks_the_rollout_option_strictly_before_any_step_up_question(stack: Stack, raw: bytes, status: int) -> None:
    stack.clock.advance(700)  # a stale session, still inside the session and access-token limits: the answer must still be the body's problem, not a step-up refusal
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=raw, headers=STEP_UP_HEADERS)
    assert response.status_code == status and code_of(response) == "request_invalid"
    assert stack.cp.calls == []


@pytest.mark.parametrize("path", [f"/sets/{SET}/rollouts/{ROLLOUT}/halt", f"/sets/{SET}/rollouts/{ROLLOUT}/promote"])
@pytest.mark.parametrize("raw, status", [
    (b'{"x": 1}', 422), (b"[]", 422), (b"null", 422), (b'"x"', 422), (b"", 400), (b"{", 400), (b'{"a": 1, "a": 2}', 400),
])
def test_halt_and_promote_take_an_empty_object_and_nothing_else(stack: Stack, path: str, raw: bytes, status: int) -> None:
    response = stack.client.post("/api/managed" + path, content=raw, headers=STEP_UP_HEADERS)
    assert response.status_code == status and code_of(response) == "request_invalid" and stack.cp.calls == []


def test_a_request_whose_body_decides_the_step_up_answer_is_a_body_problem_first(stack: Stack) -> None:
    path = f"/sets/{SET}/rollouts/{ROLLOUT}/promote"
    stack.clock.advance(700)  # past the 600 s window, well inside the session and access-token limits
    response = stack.client.post("/api/managed" + path, content=b"x", headers={**STEP_UP_HEADERS, "Content-Type": "text/plain"})
    assert response.status_code == 415 and stack.cp.calls == []


@pytest.mark.parametrize("method, path", [("POST", f"/sets/{SET}/rollback"), ("PUT", f"/sets/{SET}/policy")])
def test_a_stale_step_up_is_refused_before_the_body_is_read(stack: Stack, method: str, path: str) -> None:
    """Nothing in the body of a rollback or a policy write can change the answer, so a stale session gets 403 without the console
    reading it: a body that would be refused as a body problem (here the wrong content type) is not looked at."""
    stack.clock.advance(700)
    wrong_type = stack.client.request(method, "/api/managed" + path, content=b"x", headers={**STEP_UP_HEADERS, "Content-Type": "text/plain"})
    assert wrong_type.status_code == 403 and code_of(wrong_type) == "step_up_required"
    assert stack.cp.calls == [] and stack.session.in_flight == 0
    stack.session.stepped_up_at = stack.clock()  # fresh again: now the body is judged
    assert stack.client.request(method, "/api/managed" + path, content=b"x", headers={**STEP_UP_HEADERS, "Content-Type": "text/plain"}).status_code == 415


def test_publish_accepts_the_largest_draft_version_and_refuses_one_more(stack: Stack) -> None:
    stack.cp.on("POST", f"/api/v1/deployment-sets/{SET}/publish", 201, {"generation": 5})
    top = stack.client.post(f"/api/managed/sets/{SET}/publish", content=json.dumps({"draft_version": 2**63 - 1}), headers={**HEADERS, "If-Match": '"4"'})
    assert top.status_code == 201 and len(stack.cp.calls) == 1
    over = stack.client.post(f"/api/managed/sets/{SET}/publish", content=json.dumps({"draft_version": 2**63}), headers={**HEADERS, "If-Match": '"4"'})
    assert over.status_code == 422 and over.json()["code"] == "request_invalid"
    assert len(stack.cp.calls) == 1


def test_a_refusal_by_the_guard_gives_its_slot_back(stack: Stack) -> None:
    for _ in range(forward.PER_SESSION_LIMIT + 2):
        stack.client.post(f"/api/managed/sets/{SET}/publish", content=b'{"rollout": {}}', headers=HEADERS)
    assert stack.session.in_flight == 0 and stack.plane._in_flight == 0  # noqa: SLF001
