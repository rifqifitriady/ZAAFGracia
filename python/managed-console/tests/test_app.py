from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from conftest import FakeClock
from fake_control_plane import FakeControlPlane
from fake_idp import CLIENT_ID, FakeIdp
from fastapi.testclient import TestClient
from pki import TestCa

from zaaf_console_managed.app import LOGIN_URL, SIGNIN_ERRORS, STEP_UP_RESULTS, create_app, with_step_up_result
from zaaf_console_managed.forward import ALLOW_LIST, Route
from zaaf_console_managed.oidc import IdpUnavailable
from zaaf_console_managed.ratelimit import LOGIN_BURST
from zaaf_console_managed.settings import Settings, parse_settings

ORIGIN = "https://console.example.com"
SESSION_COOKIE = "__Host-zaaf_session"
LOGIN_COOKIE = "__Host-zaaf_login"
SET = "0b0f4a4e-2d63-4c52-9d7e-6a1f0c0e9a11"
ROLLOUT = "7c2a64f0-0e1c-4c59-8f55-4f6d1c1f2b33"
POST_ROUTE = Route("POST", "/sets/{set}/echo", "/deployment-sets/{set}/echo", timeout=20.0)


def settings_for(idp: FakeIdp, static_dir: Path, *, origin: str = ORIGIN, **overrides: Any) -> Settings:
    document: dict[str, Any] = {
        "public_origin": origin,
        "control_plane": {"url": "https://control.internal:8470"},
        "oidc": {"issuer": idp.issuer, "client_id": CLIENT_ID, "ca_file": str(idp.ca_file), "scopes": ["openid", "offline_access"]},
        "static_dir": str(static_dir),
    }
    document.update(overrides)
    return parse_settings(document)


@dataclass
class Console:
    client: TestClient
    idp: FakeIdp
    cp: FakeControlPlane
    clock: FakeClock
    settings: Settings

    def sign_in(self, *, return_path: str | None = None, **claims: Any) -> httpx2.Response:
        """Plays the whole browser round trip and returns the callback's answer."""
        url = "/auth/login" + (f"?return={return_path}" if return_path is not None else "")
        login = self.client.get(url, follow_redirects=False)
        assert login.status_code == 302, login.text
        callback = self.idp.authorize(login.headers["location"], **claims)
        return self.client.get("/auth/callback", params=callback, follow_redirects=False)

    def session(self) -> dict[str, Any]:
        response = self.client.get("/api/auth/session")
        assert response.status_code == 200, response.text
        return response.json()

    @property
    def services(self) -> Any:
        return self.client.app.state.services  # type: ignore[attr-defined]

    def stored(self) -> Any:
        """The one session in the store."""
        (session,) = self.services.sessions._sessions.values()  # noqa: SLF001
        return session

    def mutation_headers(self, token: str | None = None) -> dict[str, str]:
        return {"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json",
                "X-CSRF-Token": token if token is not None else self.session()["csrf_token"]}


@contextmanager
def build(idp: FakeIdp, clock: FakeClock, static_dir: Path, **kwargs: Any) -> Iterator[Console]:
    settings = kwargs.pop("settings", None) or settings_for(idp, static_dir)
    cp = FakeControlPlane()
    idp.auth_time_now = clock  # a sign-in is "just now" on the console's clock
    app = create_app(settings, clock=clock, plane_transport=httpx2.ASGITransport(app=cp), **kwargs)
    with TestClient(app, base_url=settings.public_origin) as client:
        yield Console(client, idp, cp, clock, settings)


@pytest.fixture
def console(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> Iterator[Console]:
    with build(idp, clock, static_dir, routes=(*ALLOW_LIST, POST_ROUTE)) as running:
        yield running


def cookie_headers(response: httpx2.Response) -> dict[str, str]:
    """Set-Cookie lines by cookie name."""
    return {line.split("=", 1)[0]: line for line in response.headers.get_list("set-cookie")}


def attributes_of(line: str) -> set[str]:
    return {part.strip().lower() for part in line.split(";")[1:]}


def location_error(response: httpx2.Response) -> str:
    assert response.status_code == 302
    parts = urlsplit(response.headers["location"])
    assert parts.path == "/signin" and not parts.netloc
    error = parse_qs(parts.query)["error"][0]
    assert error in SIGNIN_ERRORS
    assert response.headers["cache-control"] == "no-store"
    assert "max-age=0" in cookie_headers(response)[LOGIN_COOKIE].lower()  # the login cookie never outlives a failed attempt
    return error


# --- sign-in -----------------------------------------------------------------------------------------


def test_login_redirects_to_the_idp_with_pkce_and_binds_the_browser(console: Console) -> None:
    response = console.client.get("/auth/login?return=/sets/prod/", follow_redirects=False)
    assert response.status_code == 302
    query = {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}
    assert query["response_type"] == "code" and query["code_challenge_method"] == "S256"
    assert query["redirect_uri"] == ORIGIN + "/auth/callback" and query["scope"] == "openid offline_access"
    assert "prompt" not in query and "max_age" not in query
    line = cookie_headers(response)[LOGIN_COOKIE]
    attributes = attributes_of(line)
    assert {"httponly", "secure", "samesite=lax", "path=/", "max-age=600"} <= attributes
    assert not any(a.startswith("domain") for a in attributes)
    assert "no-store" in response.headers["cache-control"]


def test_the_login_cookie_value_is_the_pending_logins_binder(console: Console) -> None:
    response = console.client.get("/auth/login", follow_redirects=False)
    state = parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
    pending = console.services.logins._pending[state]  # noqa: SLF001
    assert console.client.cookies.get(LOGIN_COOKIE) == pending.binder
    assert pending.return_path == "/" and len(console.services.logins) == 1


def test_the_whole_sign_in_sets_a_strict_host_cookie_and_reveals_no_token(console: Console) -> None:
    response = console.sign_in(return_path="/sets/prod/configuration", sub="alice", preferred_username="Alice A")
    assert response.status_code == 302 and response.headers["location"] == "/sets/prod/configuration"
    cookies = cookie_headers(response)
    attributes = attributes_of(cookies[SESSION_COOKIE])
    assert {"httponly", "secure", "samesite=strict", "path=/", "max-age=28800"} <= attributes
    assert not any(a.startswith("domain") for a in attributes)
    assert "max-age=0" in cookies[LOGIN_COOKIE].lower()
    assert "no-store" in response.headers["cache-control"]
    info = console.session()
    assert (info["subject"], info["display"]) == ("alice", "Alice A")
    assert set(info) == {"subject", "display", "csrf_token", "expires_at", "idle_expires_at", "step_up_until"}
    assert info["csrf_token"] and info["csrf_token"] != console.client.cookies.get(SESSION_COOKIE)
    stored = console.stored()
    everything = json.dumps(info) + str(response.headers) + console.client.get("/api/auth/session").text
    for secret in (stored.access_token, stored.refresh_token, stored.id_token):
        assert secret and secret not in everything


def test_the_session_endpoint_reports_the_limits_as_utc_timestamps(console: Console) -> None:
    console.sign_in()  # the fake clock stands at 2023-11-14T22:13:20Z
    info = console.session()
    assert info["expires_at"] == "2023-11-15T06:13:20Z"  # 8 hours
    assert info["idle_expires_at"] == "2023-11-14T22:43:20Z"  # 30 minutes
    assert info["step_up_until"] == "2023-11-14T22:23:20Z"  # 10 minutes after sign-in
    console.clock.advance(300)
    later = console.session()
    assert later["step_up_until"] == info["step_up_until"] and later["expires_at"] == info["expires_at"]  # fixed at sign-in
    assert later["idle_expires_at"] == "2023-11-14T22:48:20Z"  # the idle limit moves with activity
    assert "no-store" in console.client.get("/api/auth/session").headers["cache-control"]


def test_the_idle_limit_never_reports_a_time_after_the_absolute_one(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    settings = settings_for(idp, static_dir, session={"absolute_seconds": 1000, "idle_seconds": 900})
    with build(idp, clock, static_dir, settings=settings) as console:
        console.sign_in()
        clock.advance(500)
        info = console.session()
        assert info["idle_expires_at"] == info["expires_at"] == "2023-11-14T22:30:00Z"  # 1000 s after sign-in, not 1400


def test_loopback_http_uses_plain_cookie_names_without_secure(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    settings = settings_for(idp, static_dir, origin="http://127.0.0.1:8480")
    with build(idp, clock, static_dir, settings=settings) as console:
        login = console.client.get("/auth/login", follow_redirects=False)
        assert set(cookie_headers(login)) == {"zaaf_login"} and "secure" not in attributes_of(cookie_headers(login)["zaaf_login"])
        response = console.client.get("/auth/callback", params=console.idp.authorize(login.headers["location"]), follow_redirects=False)
        cookies = cookie_headers(response)
        assert "zaaf_session" in cookies and "__Host-zaaf_session" not in cookies
        assert "secure" not in attributes_of(cookies["zaaf_session"]) and "samesite=strict" in attributes_of(cookies["zaaf_session"])
        assert {"httponly", "path=/"} <= attributes_of(cookies["zaaf_session"])
        assert "max-age=0" in cookies["zaaf_login"].lower()
        assert console.session()["subject"] == "alice"


def test_session_endpoint_when_signed_out_names_the_mode(console: Console) -> None:
    response = console.client.get("/api/auth/session")
    assert response.status_code == 401
    assert response.json() == {"type": "about:blank", "title": "Sign in to continue.", "status": 401, "code": "unauthenticated",
                               "request_id": response.headers["x-console-request-id"], "mode": "managed", "login_url": "/auth/login"}
    assert LOGIN_URL == "/auth/login"


def test_a_dead_session_is_session_expired_with_the_same_hints(console: Console) -> None:
    console.sign_in()
    console.clock.advance(1800)
    response = console.client.get("/api/auth/session")
    assert response.status_code == 401 and response.json()["code"] == "session_expired" and response.json()["mode"] == "managed"
    assert response.json()["login_url"] == "/auth/login"
    other = console.client.get("/api/managed/me")
    assert other.status_code == 401 and other.json()["code"] == "session_expired" and "mode" not in other.json()
    assert console.cp.calls == []


def test_idle_and_absolute_limits_follow_the_clock(console: Console) -> None:
    console.sign_in()
    first = console.session()
    console.clock.advance(1000)
    second = console.session()
    assert second["idle_expires_at"] > first["idle_expires_at"] and second["expires_at"] == first["expires_at"]


@pytest.mark.parametrize("value", ["//evil.example.com", "https://evil.example.com/", "/\\evil.example.com", "javascript:alert(1)", "/api/managed/me", "x"])
def test_open_redirect_values_land_on_the_root(console: Console, value: str) -> None:
    assert console.sign_in(return_path=value).headers["location"] == "/"


def test_a_second_sign_in_replaces_the_session_id(console: Console) -> None:
    console.sign_in()
    first = console.client.cookies.get(SESSION_COOKIE)
    console.sign_in(sub="bob")
    assert console.client.cookies.get(SESSION_COOKIE) != first
    assert console.session()["subject"] == "bob"
    assert len(console.services.sessions) == 1  # the old one was removed, not left behind


# --- tampering with the callback ----------------------------------------------------------------------


def start(console: Console) -> tuple[dict[str, str], str]:
    login = console.client.get("/auth/login", follow_redirects=False)
    return console.idp.authorize(login.headers["location"]), console.client.cookies.get(LOGIN_COOKIE) or ""


def test_callback_without_the_login_cookie_or_with_a_foreign_one(console: Console) -> None:
    callback, _ = start(console)
    console.client.cookies.delete(LOGIN_COOKIE)
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "state_invalid"
    callback, _ = start(console)
    console.client.cookies.set(LOGIN_COOKIE, "someone-elses-binder", domain="console.example.com")
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "state_invalid"
    assert SESSION_COOKIE not in console.client.cookies
    assert console.idp.token_calls == []  # nothing was exchanged


@pytest.mark.parametrize("params", [{"state": "unknown"}, {"state": ""}, {}, {"code": ""}])
def test_callback_with_a_wrong_or_missing_state_or_code(console: Console, params: dict[str, str]) -> None:
    callback, _ = start(console)
    response = console.client.get("/auth/callback", params={**callback, **params} if params != {} else {}, follow_redirects=False)
    assert location_error(response) == "state_invalid" and SESSION_COOKIE not in console.client.cookies
    assert console.idp.token_calls == []


def test_state_is_single_use_and_a_replayed_code_is_refused(console: Console) -> None:
    callback, _ = start(console)
    assert console.client.get("/auth/callback", params=callback, follow_redirects=False).status_code == 302
    assert SESSION_COOKIE in console.client.cookies
    console.client.cookies.clear()
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "state_invalid"
    assert len(console.idp.token_calls) == 1


def test_an_iss_parameter_that_is_not_the_issuer_is_refused(console: Console) -> None:
    callback, _ = start(console)
    response = console.client.get("/auth/callback", params={**callback, "iss": "https://evil.example.com"}, follow_redirects=False)
    assert location_error(response) == "state_invalid" and SESSION_COOKIE not in console.client.cookies
    assert console.idp.token_calls == []
    callback, _ = start(console)
    assert console.client.get("/auth/callback", params={**callback, "iss": console.idp.issuer}, follow_redirects=False).status_code == 302


def test_idp_errors_become_fixed_codes_and_no_idp_text(console: Console) -> None:
    start(console)
    denied = console.client.get("/auth/callback", params={"error": "access_denied", "error_description": "<script>alert(1)</script>"}, follow_redirects=False)
    assert location_error(denied) == "access_denied" and "script" not in denied.headers["location"]
    start(console)
    other = console.client.get("/auth/callback", params={"error": "interaction_required"}, follow_redirects=False)
    assert location_error(other) == "login_cancelled"


def test_an_idp_error_with_a_known_state_uses_the_state_up(console: Console) -> None:
    callback, _ = start(console)
    refused = console.client.get("/auth/callback", params={"error": "access_denied", "state": callback["state"]}, follow_redirects=False)
    assert location_error(refused) == "access_denied" and len(console.services.logins) == 0
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "state_invalid"


@pytest.mark.parametrize(
    "overrides",
    [{"nonce": "other"}, {"iss": "https://evil.example.com"}, {"aud": "someone-else"}, {"exp": 1}, {"sub": None}],
)
def test_a_bad_id_token_is_login_failed(console: Console, overrides: dict[str, Any]) -> None:
    console.idp.id_overrides = overrides
    assert location_error(console.sign_in()) == "login_failed" and SESSION_COOKIE not in console.client.cookies
    assert len(console.services.sessions) == 0


def test_alg_none_is_login_failed(console: Console) -> None:
    console.idp.id_header = {"alg": "none"}
    assert location_error(console.sign_in()) == "login_failed"


def test_an_idp_that_refuses_the_code_is_login_failed(console: Console) -> None:
    callback, _ = start(console)
    assert location_error(console.client.get("/auth/callback", params={**callback, "code": "forged"}, follow_redirects=False)) == "login_failed"


def test_idp_down_at_the_token_call(console: Console) -> None:
    callback, _ = start(console)
    console.idp.available = False
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "idp_unavailable"
    assert SESSION_COOKIE not in console.client.cookies


def test_idp_down_before_the_first_login(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    idp.available = False
    with build(idp, clock, static_dir) as console:
        response = console.client.get("/auth/login", follow_redirects=False)
        assert location_error(response) == "idp_unavailable"
        assert "location" in response.headers and not response.headers["location"].startswith("http")


def sign_in_failures(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    records = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    return [r for r in records if r["event"] == "sign_in_failed"]


def test_a_failing_callback_logs_its_reason_and_nothing_secret(console: Console, capsys: pytest.CaptureFixture[str]) -> None:
    console.idp.id_overrides = {"aud": "someone-else"}
    callback, binder = start(console)
    response = console.client.get("/auth/callback", params=callback, follow_redirects=False)
    assert location_error(response) == "login_failed"
    failures = sign_in_failures(capsys)
    assert len(failures) == 1 and failures[0]["level"] == "warn" and failures[0]["reason"]
    # The log carries a fixed reason only: never the code, state, nonce, binder or a token.
    assert all(secret not in json.dumps(failures) for secret in (callback["code"], callback["state"], binder, "someone-else"))


def test_every_sign_in_failure_names_its_reason(console: Console, capsys: pytest.CaptureFixture[str]) -> None:
    callback, _ = start(console)
    console.client.get("/auth/callback", params={**callback, "code": "forged"}, follow_redirects=False)
    callback, _ = start(console)
    console.client.get("/auth/callback", params={**callback, "state": "unknown"}, follow_redirects=False)
    start(console)
    console.client.get("/auth/callback", params={"error": "access_denied"}, follow_redirects=False)
    callback, _ = start(console)
    console.idp.available = False
    console.client.get("/auth/callback", params=callback, follow_redirects=False)
    reasons = [r["reason"] for r in sign_in_failures(capsys)]
    assert reasons == ["IdpRejected", "state_unknown", "access_denied", "IdpUnavailable"]


TRANSPORT_TEXT = ("127.0.0.1", "Errno", "CERTIFICATE", "certificate", "refused", "Connect", "SSL", "Traceback")


def assert_no_transport_text(*texts: str, port: str) -> None:
    for text in texts:
        for forbidden in (*TRANSPORT_TEXT, port):
            assert forbidden not in text, forbidden


@pytest.mark.parametrize("kind", ["refused", "tls"])
def test_an_unreachable_idp_leaks_no_transport_text_into_the_sign_in_answer_or_the_log(
    idp: FakeIdp, clock: FakeClock, static_dir: Path, tmp_path: Path, capfd: pytest.CaptureFixture[str], kind: str
) -> None:
    port = idp.issuer.rsplit(":", 1)[1]
    overrides: dict[str, Any] = {}
    if kind == "tls":  # the IdP answers, but the console does not trust its certificate
        overrides["oidc"] = {"issuer": idp.issuer, "client_id": CLIENT_ID, "ca_file": str(TestCa(tmp_path, "Another console test CA").ca_file), "scopes": ["openid"]}
    else:
        idp.stop()
    with build(idp, clock, static_dir, settings=settings_for(idp, static_dir, **overrides)) as console:
        response = console.client.get("/auth/login", follow_redirects=False)
        assert location_error(response) == "idp_unavailable"
        ready = console.client.get("/health/ready")  # the readiness probe is what logs the failed fetch
        assert ready.status_code == 503
    err = capfd.readouterr().err
    assert_no_transport_text(response.headers["location"], response.text, str(dict(response.headers)), ready.text, port=port)
    records = [json.loads(line) for line in err.splitlines()]
    assert {(record["event"], record["reason"]) for record in records if "reason" in record} == {("oidc_fetch_failed", "unreachable"), ("sign_in_failed", "IdpUnavailable")}
    assert_no_transport_text(*(json.dumps({k: v for k, v in record.items() if k != "reason"}) for record in records), port=port)


def test_an_idp_that_goes_away_leaks_no_transport_text_into_the_503_problem_or_the_log(
    idp: FakeIdp, clock: FakeClock, static_dir: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    port = idp.issuer.rsplit(":", 1)[1]
    idp.access_expires_in = 120
    with build(idp, clock, static_dir) as console:
        console.cp.on("GET", "/api/v1/me", 200, {"ok": True})
        console.sign_in()
        console.clock.advance(1000)
        idp.stop()
        capfd.readouterr()
        answer = console.client.get("/api/managed/me")
        err = capfd.readouterr().err
    assert answer.status_code == 503 and answer.json()["code"] == "idp_unavailable"
    assert_no_transport_text(answer.text, str(dict(answer.headers)), err, port=port)


def test_a_full_session_store_is_a_fixed_error(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    settings = settings_for(idp, static_dir, session={"max_sessions": 1})
    with build(idp, clock, static_dir, settings=settings) as console:
        assert console.sign_in().status_code == 302
        console.client.cookies.clear()
        assert location_error(console.sign_in(sub="bob")) == "too_many_sessions"
        assert SESSION_COOKIE not in console.client.cookies


# --- the sign-in rate limit ----------------------------------------------------------------------------


def start_logins(console: Console, count: int) -> list[httpx2.Response]:
    return [console.client.get("/auth/login", follow_redirects=False) for _ in range(count)]


def test_a_flood_of_sign_in_starts_is_refused_with_a_429_and_creates_no_pending_login(console: Console) -> None:
    answers = start_logins(console, LOGIN_BURST)
    assert {answer.status_code for answer in answers} == {302}
    console.client.cookies.clear()
    refused = console.client.get("/auth/login?return=/sets/prod/", follow_redirects=False)
    assert refused.status_code == 429 and refused.headers["content-type"] == "application/problem+json"
    body = refused.json()
    assert body["code"] == "console_busy" and body["status"] == 429 and body["request_id"] == refused.headers["x-console-request-id"]
    assert refused.headers["retry-after"] == "2" and refused.headers["cache-control"] == "no-store"
    assert LOGIN_COOKIE not in console.client.cookies and "location" not in refused.headers
    assert len(console.services.logins) == LOGIN_BURST  # the refused call created nothing, so nothing was evicted
    assert console.idp.requests["/.well-known/openid-configuration"] <= 1  # and the IdP was not asked about it


def test_the_twentieth_sign_in_start_is_served_and_the_twenty_first_is_not(console: Console) -> None:
    """The numbers are written out here on purpose: the other tests follow `LOGIN_BURST`, wherever it is set."""
    assert [answer.status_code for answer in start_logins(console, 21)] == [302] * 20 + [429]


def test_the_limit_lifts_as_the_clock_moves_and_retry_after_is_honest(console: Console) -> None:
    start_logins(console, LOGIN_BURST)
    assert console.client.get("/auth/login", follow_redirects=False).headers["retry-after"] == "2"
    console.clock.advance(0.25)
    assert console.client.get("/auth/login", follow_redirects=False).headers["retry-after"] == "2"  # 1.75 s left, rounded up
    console.clock.advance(0.75)
    assert console.client.get("/auth/login", follow_redirects=False).headers["retry-after"] == "1"  # half a token: one more second
    console.clock.advance(1.0)
    assert console.client.get("/auth/login", follow_redirects=False).status_code == 302
    assert console.client.get("/auth/login", follow_redirects=False).status_code == 429
    console.clock.advance(60.0)
    assert {answer.status_code for answer in start_logins(console, LOGIN_BURST)} == {302}  # idle time buys a burst again, no more


def test_one_address_flooding_does_not_slow_another(console: Console) -> None:
    start_logins(console, LOGIN_BURST + 1)
    with TestClient(console.client.app, base_url=ORIGIN, client=("198.51.100.9", 4000)) as other:
        assert other.get("/auth/login", follow_redirects=False).status_code == 302
    with TestClient(console.client.app, base_url=ORIGIN, client=("2001:db8:7:7::1", 4000)) as v6:
        assert {v6.get("/auth/login", follow_redirects=False).status_code for _ in range(LOGIN_BURST)} == {302}
    with TestClient(console.client.app, base_url=ORIGIN, client=("2001:db8:7:7:aaaa::2", 4000)) as same_block:
        assert same_block.get("/auth/login", follow_redirects=False).status_code == 429  # same /64: same bucket


def test_a_request_without_a_peer_address_shares_one_bucket_instead_of_failing(console: Console) -> None:
    with TestClient(console.client.app, base_url=ORIGIN, client=None) as nameless:  # type: ignore[arg-type]
        statuses = [nameless.get("/auth/login", follow_redirects=False).status_code for _ in range(LOGIN_BURST + 1)]
    assert statuses == [302] * LOGIN_BURST + [429]


def test_an_exhausted_bucket_blocks_only_the_start_of_a_sign_in(console: Console) -> None:
    login = console.client.get("/auth/login", follow_redirects=False)
    callback = console.idp.authorize(login.headers["location"], sub="alice")
    with TestClient(console.client.app, base_url=ORIGIN) as flooder:  # another browser, the same address
        assert {flooder.get("/auth/login", follow_redirects=False).status_code for _ in range(LOGIN_BURST - 1)} == {302}
        assert flooder.get("/auth/login", follow_redirects=False).status_code == 429
    assert console.client.get("/auth/callback", params=callback, follow_redirects=False).headers["location"] == "/"  # the one in progress finishes
    assert console.session()["subject"] == "alice"
    assert console.client.get("/health/live").status_code == 200
    assert console.client.get("/").status_code == 200


def test_the_rate_limited_request_is_in_the_log_with_its_code_and_nothing_else(console: Console, capfd: pytest.CaptureFixture[str]) -> None:
    start_logins(console, LOGIN_BURST)
    capfd.readouterr()
    console.client.get("/auth/login?return=/secret-path/", follow_redirects=False)
    (line,) = [json.loads(text) for text in capfd.readouterr().err.strip().splitlines()]
    assert line["event"] == "request" and line["route"] == "/auth/login" and line["status"] == 429 and line["code"] == "console_busy"
    assert "secret-path" not in json.dumps(line)


# --- sign-out, CSRF and the allow-list ---------------------------------------------------------------


def logout(console: Console, token: str | None) -> httpx2.Response:
    headers = {"Origin": ORIGIN, "X-ZAAF-Console": "1", **({"X-CSRF-Token": token} if token is not None else {})}
    return console.client.post("/api/auth/logout", headers=headers)


def test_logout_needs_the_csrf_token_and_returns_the_idp_logout_url(console: Console) -> None:
    console.sign_in()
    token = console.session()["csrf_token"]
    for bad in (None, "wrong", token[:-1], token + "x", ""):
        refused = logout(console, bad)
        assert refused.status_code == 403 and refused.json()["code"] == "csrf_invalid"
        assert SESSION_COOKIE not in cookie_headers(refused)
    assert console.client.get("/api/auth/session").status_code == 200
    response = logout(console, token)
    assert response.status_code == 200
    url = urlsplit(response.json()["logout_url"])
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert url.path == "/logout" and query["post_logout_redirect_uri"] == ORIGIN + "/" and query["id_token_hint"].count(".") == 2
    line = cookie_headers(response)[SESSION_COOKIE]
    assert "max-age=0" in line.lower() and {"httponly", "secure", "samesite=strict", "path=/"} <= attributes_of(line)
    assert len(console.services.sessions) == 0
    assert console.client.get("/api/auth/session").json()["code"] == "unauthenticated"


def test_logout_hands_over_the_id_token_that_was_verified_at_sign_in(console: Console) -> None:
    console.sign_in()
    stored = console.stored()
    response = logout(console, console.session()["csrf_token"])
    assert parse_qs(urlsplit(response.json()["logout_url"]).query)["id_token_hint"] == [stored.id_token]


def test_logout_is_idempotent_and_the_missing_end_session_endpoint_is_null(console: Console) -> None:
    again = logout(console, None)
    assert again.status_code == 200 and again.json() == {"logout_url": None}
    assert "max-age=0" in cookie_headers(again)[SESSION_COOKIE].lower()
    console.idp.end_session = False
    console.services.oidc._discovery = None  # noqa: SLF001
    console.sign_in()
    assert logout(console, console.session()["csrf_token"]).json() == {"logout_url": None}
    assert len(console.services.sessions) == 0, "the session ends even when the IdP has no logout endpoint"


def test_logout_ends_the_session_even_when_the_idp_is_down(console: Console) -> None:
    console.sign_in()
    token = console.session()["csrf_token"]
    console.idp.available = False
    console.services.oidc._discovery = None  # noqa: SLF001
    response = logout(console, token)
    assert response.status_code == 200 and response.json() == {"logout_url": None}
    assert len(console.services.sessions) == 0


def test_logout_still_signs_out_when_the_idp_url_cannot_be_built(console: Console, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    console.sign_in()
    token = console.session()["csrf_token"]
    capfd.readouterr()

    async def broken(id_token: str | None) -> str | None:
        raise RuntimeError("boom with https://secret.internal/")

    monkeypatch.setattr(console.services.oidc, "end_session_url", broken)
    response = logout(console, token)
    assert response.status_code == 200 and response.json() == {"logout_url": None}
    assert "max-age=0" in cookie_headers(response)[SESSION_COOKIE].lower()
    assert len(console.services.sessions) == 0
    logs = capfd.readouterr().err
    assert '"reason":"RuntimeError"' in logs and "secret.internal" not in logs and "boom" not in logs


def test_logout_without_the_custom_headers_never_reaches_the_session(console: Console) -> None:
    console.sign_in()
    assert console.client.post("/api/auth/logout").status_code == 403
    assert console.client.post("/api/auth/logout", headers={"Origin": "https://evil.example.com", "X-ZAAF-Console": "1"}).status_code == 403
    assert console.client.get("/api/auth/session").status_code == 200


def test_managed_calls_need_a_session_before_anything_else(console: Console) -> None:
    for path in ("/api/managed/me", "/api/managed/nothing", "/api/managed", "/api/managed/"):
        response = console.client.get(path)
        assert response.status_code == 401 and response.json()["code"] == "unauthenticated"
        assert "mode" not in response.json()
    assert console.cp.calls == []


def test_managed_get_forwards_the_users_token_and_unknown_paths_are_404(console: Console) -> None:
    console.cp.on("GET", "/api/v1/me", 200, {"subject": "alice"})
    console.sign_in()
    assert console.client.get("/api/managed/me").json() == {"subject": "alice"}
    stored = console.stored()
    assert console.cp.calls[0].headers["authorization"] == f"Bearer {stored.access_token}"
    assert console.client.get("/api/managed/nothing").status_code == 404
    assert len(console.cp.calls) == 1


def test_a_managed_mutation_needs_the_session_csrf_token(console: Console) -> None:
    console.cp.on("POST", f"/api/v1/deployment-sets/{SET}/echo", 201, {"ok": True})
    console.sign_in()
    url = f"/api/managed/sets/{SET}/echo"
    base = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json"}
    for headers in (base, {**base, "X-CSRF-Token": "wrong"}, {**base, "X-CSRF-Token": ""}):
        response = console.client.post(url, content=b"{}", headers=headers)
        assert response.status_code == 403 and response.json()["code"] == "csrf_invalid"
    assert console.cp.calls == []
    ok = console.client.post(url, content=b"{}", headers={**base, "X-CSRF-Token": console.session()["csrf_token"]})
    assert ok.status_code == 201 and len(console.cp.calls) == 1
    call = console.cp.calls[0]
    assert (call.method, call.body, call.headers["content-type"]) == ("POST", b"{}", "application/json")
    assert "x-csrf-token" not in call.headers and "origin" not in call.headers and "cookie" not in call.headers


REAL_WRITES = [
    ("POST", "/api/managed/sets", {"name": "search"}),
    ("PUT", f"/api/managed/sets/{SET}/draft", {"document": {}}),
    ("POST", f"/api/managed/sets/{SET}/draft/validate", {}),
    ("POST", f"/api/managed/sets/{SET}/publish", {"draft_version": 1}),
    ("POST", f"/api/managed/sets/{SET}/rollback", {"generation": 1, "reset_draft": False, "draft_version": None}),
    ("POST", f"/api/managed/sets/{SET}/rollouts/{ROLLOUT}/halt", {}),
    ("POST", f"/api/managed/sets/{SET}/rollouts/{ROLLOUT}/promote", {}),
    ("PUT", f"/api/managed/sets/{SET}/policy", {"canary_soak_seconds": 0, "max_stale_seconds": None}),
]
STEP_UP_WRITES = [write for write in REAL_WRITES if write[1].endswith(("/rollback", "/promote", "/policy"))]


@pytest.mark.parametrize("method, url, body", REAL_WRITES)
def test_every_write_needs_the_whole_csrf_set(console: Console, method: str, url: str, body: dict) -> None:
    console.sign_in()
    token = console.session()["csrf_token"]
    good = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json", "X-CSRF-Token": token, "If-Match": '"1"'}
    refusals = {
        "no csrf token": ({k: v for k, v in good.items() if k != "X-CSRF-Token"}, "csrf_invalid"),
        "wrong csrf token": ({**good, "X-CSRF-Token": token[:-1] + ("a" if token[-1] != "a" else "b")}, "csrf_invalid"),
        "no console header": ({k: v for k, v in good.items() if k != "X-ZAAF-Console"}, "csrf_invalid"),
        "no origin": ({k: v for k, v in good.items() if k != "Origin"}, "forbidden_origin"),
        "other origin": ({**good, "Origin": "https://evil.example.com"}, "forbidden_origin"),
        "cross-site fetch": ({**good, "Sec-Fetch-Site": "cross-site"}, "forbidden_origin"),
    }
    console.cp.script_real_shapes(SET, ROLLOUT)
    for name, (headers, code) in refusals.items():
        response = console.client.request(method, url, content=json.dumps(body), headers=headers)
        assert response.status_code == 403 and response.json()["code"] == code, name
    assert console.cp.calls == []  # none of the refusals reached the control plane
    console.cp.on(method, url.removeprefix("/api/managed").replace("/sets", "/api/v1/deployment-sets", 1), 200, {"ok": True})
    ok = console.client.request(method, url, content=json.dumps(body), headers=good)
    assert ok.status_code == 200 and len(console.cp.calls) == 1


@pytest.mark.parametrize("method, url, body", REAL_WRITES)
def test_a_write_without_a_session_is_401_and_reaches_nothing(console: Console, method: str, url: str, body: dict) -> None:
    response = console.client.request(method, url, content=json.dumps(body), headers={"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json", "X-CSRF-Token": "x"})
    assert response.status_code == 401 and response.json()["code"] == "unauthenticated" and console.cp.calls == []


@pytest.mark.parametrize("method, url, body", STEP_UP_WRITES)
def test_the_csrf_checks_come_before_the_step_up_answer(console: Console, method: str, url: str, body: dict) -> None:
    console.sign_in()
    token = console.session()["csrf_token"]
    console.clock.advance(601)  # the step-up is stale
    good = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json", "X-CSRF-Token": token, "If-Match": '"1"'}
    for name, headers, code in (("no token", {k: v for k, v in good.items() if k != "X-CSRF-Token"}, "csrf_invalid"),
                                ("other origin", {**good, "Origin": "https://evil.example.com"}, "forbidden_origin")):
        response = console.client.request(method, url, content=json.dumps(body), headers=headers)
        assert response.status_code == 403 and response.json()["code"] == code, name
    response = console.client.request(method, url, content=json.dumps(body), headers=good)
    assert response.status_code == 403 and response.json()["code"] == "step_up_required"
    assert console.cp.calls == []


def test_the_step_up_refusal_is_logged_with_its_code_and_without_the_body(console: Console, capfd: pytest.CaptureFixture[str]) -> None:
    console.sign_in()
    console.clock.advance(601)
    headers = console.mutation_headers()
    capfd.readouterr()
    console.client.post(f"/api/managed/sets/{SET}/publish", content=b'{"draft_version": 1, "rollout": {"mode": "immediate"}}', headers={**headers, "If-Match": '"1"'})
    lines = [json.loads(line) for line in capfd.readouterr().err.splitlines() if line.startswith("{")]
    request = [line for line in lines if line.get("event") == "request" and line.get("code") == "step_up_required"]
    assert len(request) == 1 and request[0]["status"] == 403 and request[0]["route"].endswith("{path:path}")
    assert "immediate" not in json.dumps(lines)


@pytest.mark.parametrize("method", ["HEAD", "DELETE", "PATCH", "TRACE"])
def test_every_method_reaches_the_forwarder_which_answers_404(console: Console, method: str) -> None:
    """Not Starlette's 405: the allow-list is the only judge of what exists under /api/managed."""
    console.sign_in()
    url = "/api/managed/me"
    assert console.client.request(method, url).status_code == 403  # no Origin: refused before the app
    headers = {"Origin": ORIGIN, "X-ZAAF-Console": "1"}
    assert console.client.request(method, url, headers=headers).status_code == 403  # no CSRF token: refused by the app
    assert console.client.request(method, url, headers={**headers, "X-CSRF-Token": "wrong"}).status_code == 403
    answer = console.client.request(method, url, headers={**headers, "X-CSRF-Token": console.session()["csrf_token"]})
    assert answer.status_code == 404
    if method != "HEAD":
        assert answer.json()["code"] == "not_found"
    assert console.cp.calls == []


@pytest.mark.parametrize("method", ["HEAD", "DELETE", "PATCH", "TRACE", "POST", "PUT"])
def test_every_method_needs_a_session_first(console: Console, method: str) -> None:
    headers = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "X-CSRF-Token": "anything"}
    assert console.client.request(method, "/api/managed/me", headers=headers).status_code == 401
    assert console.client.request(method, "/api/managed", headers=headers).status_code == 401
    assert console.cp.calls == []


def test_the_bare_managed_prefix_is_a_404_for_a_signed_in_user(console: Console) -> None:
    console.sign_in()
    assert console.client.get("/api/managed").json()["code"] == "not_found"
    assert console.client.get("/api/managed/").json()["code"] == "not_found"
    assert console.client.post("/api/managed", headers=console.mutation_headers(), content=b"{}").status_code == 404
    assert console.cp.calls == []


def test_the_path_reaches_the_forwarder_unchanged(console: Console) -> None:
    """Starlette's `{path:path}` drops a final newline; the forwarder compares what it is given with the raw path."""
    console.cp.script_real_shapes(SET, "7c2a64f0-0e1c-4c59-8f55-4f6d1c1f2b33")
    console.sign_in()
    assert console.client.get(f"/api/managed/sets/{SET}").status_code == 200
    console.cp.calls.clear()
    assert console.client.get(f"/api/managed/sets/{SET}%0a").status_code == 404
    assert console.client.get(f"/api/managed/sets/{SET}/revisions%0a").status_code == 404
    assert console.cp.calls == []


def test_a_refusal_before_the_control_plane_is_not_a_secret_leak_or_a_session_end(console: Console) -> None:
    console.sign_in()
    for path in ("/api/managed/nothing", f"/api/managed/sets/{SET}/revisions?evil=1", "/api/managed/sets/x"):
        assert console.client.get(path).status_code in (400, 404)
    assert console.session()["subject"] == "alice"


def test_a_refresh_failure_signs_the_user_out_through_the_app(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    idp.access_expires_in = 120
    with build(idp, clock, static_dir) as console:
        console.cp.on("GET", "/api/v1/me", 200, {"ok": True})
        console.sign_in()
        assert console.client.get("/api/managed/me").status_code == 200
        idp.fail_refresh = True
        console.clock.advance(70)  # 50 s of access left: a refresh is due
        response = console.client.get("/api/managed/me")
        assert response.status_code == 401 and response.json()["code"] == "session_expired"
        assert len(console.cp.calls) == 1
        # The forwarder ended the session. The cookie stays, as it does for a session that dies at lookup:
        # every later call answers `session_expired` (never `unauthenticated`), so the SPA's held-draft
        # panel sees one state until the user signs in again.
        assert SESSION_COOKIE not in cookie_headers(response) and SESSION_COOKIE in console.client.cookies
        assert len(console.services.sessions) == 0
        for path in ("/api/auth/session", "/api/managed/me"):
            again = console.client.get(path)
            assert again.status_code == 401 and again.json()["code"] == "session_expired"
        assert len(console.cp.calls) == 1


def test_a_mutation_the_control_plane_refuses_with_401_ends_the_session_and_keeps_the_cookie(console: Console) -> None:
    console.cp.on("POST", f"/api/v1/deployment-sets/{SET}/echo", 201, {"ok": True})
    console.sign_in()
    console.cp.accepted_token = "some-other-token"
    response = console.client.post(f"/api/managed/sets/{SET}/echo", content=b"{}", headers=console.mutation_headers())
    assert response.status_code == 401 and response.json()["code"] == "session_expired"
    assert SESSION_COOKIE not in cookie_headers(response) and len(console.services.sessions) == 0
    assert console.client.get("/api/auth/session").json()["code"] == "session_expired"
    assert len(console.cp.calls) == 1  # never retried


def test_other_failures_leave_the_session_cookie_alone(console: Console) -> None:
    console.cp.on("GET", "/api/v1/me", 403, {"code": "forbidden", "status": 403, "title": "No."})
    console.sign_in()
    for path in ("/api/managed/me", "/api/managed/nothing"):
        assert SESSION_COOKIE not in cookie_headers(console.client.get(path))
    assert console.session()["subject"] == "alice"


# --- what counts as activity --------------------------------------------------------------------------


@pytest.mark.parametrize("idp_up", [True, False])
def test_a_503_idp_unavailable_does_not_keep_the_session_alive(idp: FakeIdp, clock: FakeClock, static_dir: Path, idp_up: bool) -> None:
    """A tab that keeps polling while the IdP is down must not hold a session open past its idle limit."""
    idp.access_expires_in = 120
    with build(idp, clock, static_dir) as console:
        console.cp.on("GET", "/api/v1/me", 200, {"ok": True})
        console.sign_in()
        console.clock.advance(1000)  # the access token is long expired, the session is 1000 s idle
        idp.available = idp_up
        answer = console.client.get("/api/managed/me")
        if idp_up:
            assert answer.status_code == 200
        else:
            assert answer.status_code == 503 and answer.json()["code"] == "idp_unavailable" and answer.headers["retry-after"] == "5"
            assert SESSION_COOKIE not in cookie_headers(answer) and len(console.services.sessions) == 1  # signed in, not ended
        console.clock.advance(900)  # 1900 s after sign-in: over the 1800 s idle limit unless the call at 1000 counted
        idp.available = True
        after = console.client.get("/api/auth/session")
        assert after.status_code == (200 if idp_up else 401)
        if not idp_up:
            assert after.json()["code"] == "session_expired"


def test_the_503_does_not_end_the_session_while_there_is_time(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    idp.access_expires_in = 120
    with build(idp, clock, static_dir) as console:
        console.cp.on("GET", "/api/v1/me", 200, {"ok": True})
        console.sign_in()
        console.clock.advance(300)
        idp.available = False
        assert console.client.get("/api/managed/me").status_code == 503
        assert console.client.get("/api/managed/me").status_code == 503
        idp.available = True
        console.clock.advance(10)  # past the back-off of 5 s
        assert console.client.get("/api/managed/me").status_code == 200  # the held refresh token still works


def test_a_wrong_csrf_token_does_not_count_as_activity(console: Console) -> None:
    console.cp.on("POST", f"/api/v1/deployment-sets/{SET}/echo", 201, {"ok": True})
    console.sign_in()
    console.clock.advance(1000)
    wrong = console.client.post(f"/api/managed/sets/{SET}/echo", content=b"{}", headers=console.mutation_headers("wrong"))
    assert wrong.status_code == 403
    console.clock.advance(900)
    assert console.client.get("/api/auth/session").json()["code"] == "session_expired"


def test_an_ordinary_call_keeps_the_session_alive(console: Console) -> None:
    console.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    console.sign_in()
    for _ in range(3):
        console.clock.advance(1000)
        assert console.client.get("/api/managed/me").status_code == 200
    assert console.session()["subject"] == "alice"  # 3000 s after sign-in, never idle for 1800 s


@pytest.mark.parametrize("path", ["/api/managed/me", "/api/managed/nothing", f"/api/managed/sets/{SET}/revisions?evil=1"])
def test_any_answer_that_is_not_the_idp_being_down_counts_as_activity(console: Console, path: str) -> None:
    """A control-plane answer, and a refusal the console makes itself (404, 400), are the user's activity."""
    console.cp.on("GET", "/api/v1/me", 502, {"code": "x", "status": 502, "title": "x"})
    console.sign_in()
    console.clock.advance(1000)
    assert console.client.get(path).status_code in (400, 404, 502)
    console.clock.advance(900)
    assert console.client.get("/api/auth/session").status_code == 200


POLL = {"X-ZAAF-Poll": "1"}


@pytest.mark.parametrize("path", ["/api/managed/me", "/api/auth/session"])
def test_polls_alone_let_a_session_idle_out(console: Console, path: str) -> None:
    """A visible tab polls every few seconds; that must not hold a session open past its 30 minute idle limit."""
    console.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    console.sign_in()
    for _ in range(5):
        console.clock.advance(300)
        assert console.client.get(path, headers=POLL).status_code == 200  # up to 1500 s: alive
    console.clock.advance(300)  # 1800 s since the last real activity
    dead = console.client.get(path, headers=POLL)
    assert dead.status_code == 401 and dead.json()["code"] == "session_expired"


def test_a_poll_does_not_move_the_idle_limit_it_reports(console: Console) -> None:
    console.sign_in()
    before = console.session()["idle_expires_at"]
    console.clock.advance(600)
    assert console.client.get("/api/auth/session", headers=POLL).json()["idle_expires_at"] == before
    assert console.session()["idle_expires_at"] > before  # a call of the user's own does


def test_a_call_of_the_users_own_still_resets_the_timer_between_polls(console: Console) -> None:
    console.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    console.sign_in()
    console.clock.advance(1000)
    assert console.client.get("/api/managed/me", headers=POLL).status_code == 200
    console.clock.advance(500)
    assert console.client.get("/api/managed/me").status_code == 200  # user-initiated: the timer restarts at 1500 s
    console.clock.advance(1000)
    assert console.client.get("/api/managed/me", headers=POLL).status_code == 200  # 2500 s after sign-in, 1000 s idle
    console.clock.advance(800)
    assert console.client.get("/api/auth/session", headers=POLL).status_code == 401  # 1800 s since the call of 1500 s


@pytest.mark.parametrize("value", ["0", "true", "1, 1", " ", "yes", "01"])
def test_only_the_value_1_marks_a_poll(console: Console, value: str) -> None:
    console.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    console.sign_in()
    console.clock.advance(1000)
    assert console.client.get("/api/managed/me", headers={"X-ZAAF-Poll": value}).status_code == 200
    console.clock.advance(900)
    assert console.client.get("/api/auth/session").status_code == 200


def test_a_mutation_is_never_a_poll(console: Console) -> None:
    console.cp.on("POST", f"/api/v1/deployment-sets/{SET}/echo", 201, {"ok": True})
    console.sign_in()
    headers = {**console.mutation_headers(), **POLL}  # read the token first: reading it is itself a call of the user's
    console.clock.advance(1000)
    answer = console.client.post(f"/api/managed/sets/{SET}/echo", content=b"{}", headers=headers)
    assert answer.status_code == 201
    console.clock.advance(900)
    assert console.client.get("/api/auth/session").status_code == 200


def test_the_poll_header_never_reaches_the_control_plane(console: Console) -> None:
    console.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    console.sign_in()
    assert console.client.get("/api/managed/me", headers=POLL).status_code == 200
    (call,) = console.cp.calls
    assert not any("poll" in name for name in call.headers)


# --- health and the SPA ------------------------------------------------------------------------------


def test_health(console: Console) -> None:
    probe = TestClient(console.client.app, base_url="https://10.0.0.5:8480")
    assert probe.get("/health/live").json() == {"status": "live"}
    console.cp.on("GET", "/health/live", 200, {"status": "live"})
    ready = probe.get("/health/ready")
    assert ready.status_code == 200 and ready.json() == {"status": "ready"}
    assert ready.headers["cache-control"] == "no-store"
    console.idp.available = False
    console.services.oidc._keys_at = None  # noqa: SLF001
    console.services.oidc._last_attempt = None  # noqa: SLF001
    down = probe.get("/health/ready")
    assert down.status_code == 503 and down.json() == {"status": "not_ready", "reasons": ["idp_unavailable"]}
    console.cp.scripted.clear()
    console.clock.advance(3)  # the control plane's answer is kept for 3 s
    both = probe.get("/health/ready")
    assert both.status_code == 503 and both.json()["reasons"] == ["idp_unavailable", "control_plane_unreachable"]
    console.idp.available = True
    console.services.oidc._last_attempt = None  # noqa: SLF001
    console.services.oidc._keys_at = None  # noqa: SLF001
    console.clock.advance(3)
    only = probe.get("/health/ready")
    assert only.status_code == 503 and only.json() == {"status": "not_ready", "reasons": ["control_plane_unreachable"]}
    assert console.cp.calls[-1].headers.get("authorization") is None, "readiness never sends a token"


def test_readiness_asks_the_control_plane_once_in_three_seconds(console: Console) -> None:
    probe = TestClient(console.client.app, base_url="https://10.0.0.5:8480")
    console.cp.on("GET", "/health/live", 200, {"status": "live"})
    for _ in range(10):
        assert probe.get("/health/ready").status_code == 200
    assert len(console.cp.calls) == 1
    console.clock.advance(3)
    assert probe.get("/health/ready").status_code == 200 and len(console.cp.calls) == 2


def test_the_spa_is_served_on_the_same_origin_and_the_api_never_falls_back_to_it(console: Console) -> None:
    page = console.client.get("/sets/prod/")
    assert page.status_code == 200 and "<title>console</title>" in page.text
    assert page.headers["content-security-policy"].startswith("default-src 'none'")
    assert console.client.get("/assets/app.js").text == "console.log('app')"
    for path in ("/api/nothing", "/auth/nothing", "/health/nothing"):
        missing = console.client.get(path)
        assert missing.status_code == 404 and missing.json()["code"] == "not_found"
    wrong_method = console.client.post("/api/auth/session", headers={"Origin": ORIGIN, "X-ZAAF-Console": "1"})
    assert wrong_method.status_code == 405 and wrong_method.json()["code"] == "method_not_allowed"
    assert wrong_method.headers["content-type"] == "application/problem+json"


def test_the_request_log_names_the_route_template_the_subject_and_the_set(console: Console, capfd: pytest.CaptureFixture[str]) -> None:
    console.cp.script_real_shapes(SET, "7c2a64f0-0e1c-4c59-8f55-4f6d1c1f2b33")
    console.sign_in()
    capfd.readouterr()
    assert console.client.get(f"/api/managed/sets/{SET}/policy").status_code == 200
    (line,) = [json.loads(text) for text in capfd.readouterr().err.strip().splitlines()]
    assert line["event"] == "request" and line["route"] == "/api/managed/{path:path}" and line["status"] == 200
    assert (line["subject"], line["set_id"], line["upstream_request_id"]) == ("alice", SET, "cp-req-1")


# --- no secret anywhere ------------------------------------------------------------------------------


def test_no_secret_value_reaches_a_log_a_response_or_a_problem(idp: FakeIdp, clock: FakeClock, static_dir: Path, tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    secret_file = tmp_path / "client-secret"
    secret_file.write_text("CANARY-CLIENT-SECRET\n")
    secret_file.chmod(0o600)
    idp.secret = "CANARY-CLIENT-SECRET"
    settings = parse_settings({
        "public_origin": ORIGIN, "control_plane": {"url": "https://control.internal:8470"}, "static_dir": str(static_dir),
        "oidc": {"issuer": idp.issuer, "client_id": CLIENT_ID, "ca_file": str(idp.ca_file), "client_secret_file": str(secret_file)},
    })
    idp.access_claims = {"canary": "CANARY-IN-ACCESS-TOKEN"}
    with build(idp, clock, static_dir, settings=settings, routes=(*ALLOW_LIST, POST_ROUTE)) as console:
        seen: list[str] = []

        def keep(response: httpx2.Response) -> httpx2.Response:
            seen.append(response.text + "".join(v for k, v in response.headers.items() if k.lower() != "set-cookie"))
            return response

        login = keep(console.client.get("/auth/login", follow_redirects=False))
        callback = console.idp.authorize(login.headers["location"])
        keep(console.client.get("/auth/callback", params=callback, follow_redirects=False))
        stored = console.stored()
        cookie = console.client.cookies.get(SESSION_COOKIE)
        csrf = keep(console.client.get("/api/auth/session")).json()["csrf_token"]
        console.cp.scripted.clear()
        keep(console.client.get("/api/managed/me"))  # the control plane answers 404: the problem must not echo anything
        body = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json", "X-CSRF-Token": csrf}
        keep(console.client.post(f"/api/managed/sets/{SET}/echo", content=b'{"canary": "CANARY-REQUEST-BODY"}', headers=body))
        keep(console.client.get("/api/managed/sets/not-a-uuid"))
        keep(console.client.get("/auth/callback", params={"state": "CANARY-STATE", "code": "CANARY-CODE"}, follow_redirects=False))
        # The IdP's logout URL carries the ID token as `id_token_hint` by design (spec §5.2): it is the one
        # response allowed to hold it, so it is not collected.
        assert console.client.post("/api/auth/logout", headers={**body}).json()["logout_url"]
        logs = capfd.readouterr().err
        canaries = ["CANARY-CLIENT-SECRET", "CANARY-IN-ACCESS-TOKEN", "CANARY-REQUEST-BODY", "CANARY-STATE", "CANARY-CODE",
                    stored.access_token, stored.refresh_token, stored.id_token, cookie, csrf, callback["code"], callback["state"], "code_verifier"]
        # The CSRF token and the `state` are meant for the browser (the session body, the IdP redirect).
        browser_values = {csrf, callback["state"]}
        for value in canaries:
            assert value
            assert value not in logs, f"{value[:12]} reached the log"
            if value not in browser_values:
                assert all(value not in text for text in seen), f"{value[:12]} reached a response"
        assert json.loads(logs.strip().splitlines()[0])["event"] == "request"
        assert all(json.loads(line)["event"] for line in logs.strip().splitlines())


def test_step_up_until_follows_the_configured_window(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    settings = settings_for(idp, static_dir, step_up={"window_seconds": 120})
    with build(idp, clock, static_dir, settings=settings) as console:
        console.sign_in()
        assert console.session()["step_up_until"] == "2023-11-14T22:15:20Z"  # sign-in plus 120 s
        console.clock.advance(30)
        assert console.session()["step_up_until"] == "2023-11-14T22:15:20Z"  # anchored to the step-up, not to the request


def test_step_up_until_is_the_absolute_end_when_step_up_is_off(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    settings = settings_for(idp, static_dir, step_up={"enabled": False})
    with build(idp, clock, static_dir, settings=settings) as console:
        console.sign_in()
        info = console.session()
        assert info["step_up_until"] == info["expires_at"]  # the SPA never asks for a step-up the server would not ask for


# --- step-up -----------------------------------------------------------------------------------------

RETURN = "/sets/prod/configuration/policy"


def start_step_up(console: Console, return_path: str = RETURN) -> httpx2.Response:
    return console.client.get("/auth/step-up", params={"return": return_path}, follow_redirects=False)


def finish_step_up(console: Console, start: httpx2.Response, **claims: Any) -> httpx2.Response:
    """Plays the IdP and the browser coming back. The Strict session cookie is not sent on a cross-site redirect back, so the
    test client's copy is taken out of the jar for the callback and put back after it."""
    claims.setdefault("auth_time", int(console.clock()))
    callback = console.idp.authorize(start.headers["location"], **claims)
    jar = console.client.cookies
    kept = jar.get(SESSION_COOKIE)
    jar.delete(SESSION_COOKIE)
    try:
        return console.client.get("/auth/callback", params=callback, follow_redirects=False)
    finally:
        if kept is not None:
            jar.set(SESSION_COOKIE, kept)


def test_step_up_without_a_session_goes_to_sign_in_and_back(console: Console) -> None:
    response = start_step_up(console)
    assert response.status_code == 302
    assert response.headers["location"] == f"/auth/login?return={RETURN.replace('/', '%2F')}"
    assert not console.services.logins._pending  # noqa: SLF001 - nothing was created, nobody was asked


def test_step_up_sends_the_browser_to_the_idp_for_a_fresh_login(console: Console) -> None:
    console.sign_in()
    response = start_step_up(console)
    assert response.status_code == 302
    query = {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}
    assert query["prompt"] == "login" and query["max_age"] == "0" and query["code_challenge_method"] == "S256"
    assert query["redirect_uri"] == ORIGIN + "/auth/callback"
    assert "max-age=600" in cookie_headers(response)[LOGIN_COOKIE].lower() and "samesite=lax" in cookie_headers(response)[LOGIN_COOKIE].lower()
    assert SESSION_COOKIE not in cookie_headers(response)  # the session cookie is not touched
    assert "no-store" in response.headers["cache-control"]


def test_a_good_step_up_renews_the_window_and_changes_nothing_else(console: Console) -> None:
    console.sign_in()
    before = console.stored()
    id_before, tokens_before = before.id, (before.access_token, before.refresh_token, before.id_token, before.csrf_token)
    console.clock.advance(700)  # the window (600 s) has passed
    assert console.session()["step_up_until"] == "2023-11-14T22:23:20Z"
    start = start_step_up(console)
    done = finish_step_up(console, start)
    assert done.status_code == 302 and done.headers["location"] == RETURN + "?stepup=ok"
    assert "max-age=0" in cookie_headers(done)[LOGIN_COOKIE].lower() and SESSION_COOKIE not in cookie_headers(done)
    assert "no-store" in done.headers["cache-control"]
    after = console.stored()
    assert after.id == id_before and (after.access_token, after.refresh_token, after.id_token, after.csrf_token) == tokens_before
    assert console.session()["step_up_until"] == "2023-11-14T22:35:00Z"  # 700 s after sign-in plus 600 s
    assert after.authenticated_at == before.authenticated_at  # sign-in time stays; only the step-up clock moved


def test_the_return_path_keeps_its_query_and_fragment(console: Console) -> None:
    console.sign_in()
    done = finish_step_up(console, start_step_up(console, "/sets/prod/configuration/policy?tab=1#top"))
    assert done.headers["location"] == "/sets/prod/configuration/policy?tab=1&stepup=ok#top"


@pytest.mark.parametrize("given", ["//evil.example.com/x", "https://evil.example.com", "/auth/login", "/api/managed/me", "/%2fevil"])
def test_an_unsafe_return_path_lands_on_the_root(console: Console, given: str) -> None:
    console.sign_in()
    done = finish_step_up(console, start_step_up(console, given))
    assert done.headers["location"] == "/?stepup=ok"


@pytest.mark.parametrize("claims", [
    {"sub": "mallory"},                                       # another person signed in at the IdP
    {"auth_time": 1_700_000_000 - 120},                       # a login older than 60 s (the clock stands at 1 700 000 000)
    {"auth_time": 1_700_000_000 + 120},                       # from the future, beyond the allowed skew
])
def test_a_step_up_that_does_not_match_leaves_the_session_unchanged(console: Console, claims: dict[str, Any]) -> None:
    console.sign_in()
    console.clock.advance(700)
    stepped = console.stored().stepped_up_at
    claims = {**claims, **({"auth_time": claims["auth_time"] + 700} if "auth_time" in claims else {})}
    done = finish_step_up(console, start_step_up(console), **claims)
    assert done.status_code == 302 and done.headers["location"] == RETURN + "?stepup=step_up_failed"
    assert console.stored().stepped_up_at == stepped
    assert console.session()["subject"] == "alice"  # still signed in, as before


def test_a_step_up_without_auth_time_fails(console: Console) -> None:
    console.sign_in()
    console.idp.id_overrides = {"auth_time": None}
    done = finish_step_up(console, start_step_up(console))
    assert done.headers["location"] == RETURN + "?stepup=step_up_failed"


def test_a_little_clock_skew_is_allowed(console: Console) -> None:
    console.sign_in()
    done = finish_step_up(console, start_step_up(console), auth_time=int(console.clock()) + 5)
    assert done.headers["location"] == RETURN + "?stepup=ok"


@pytest.mark.parametrize("error, code", [("access_denied", "access_denied"), ("login_required", "login_cancelled"), ("server_error", "login_cancelled")])
def test_an_idp_refusal_comes_back_as_a_fixed_code(console: Console, error: str, code: str) -> None:
    console.sign_in()
    start = start_step_up(console)
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    done = console.client.get("/auth/callback", params={"error": error, "state": state, "error_description": "<script>"}, follow_redirects=False)
    assert done.headers["location"] == RETURN + f"?stepup={code}"
    assert "script" not in done.text and console.session()["subject"] == "alice"


def test_an_idp_that_goes_down_between_the_two_steps_says_so(console: Console) -> None:
    console.sign_in()
    start = start_step_up(console)
    console.idp.available = False
    done = finish_step_up(console, start)
    assert done.headers["location"] == RETURN + "?stepup=idp_unavailable"


def test_a_step_up_whose_session_ended_in_between_is_a_state_error(console: Console) -> None:
    console.sign_in()
    start = start_step_up(console)
    console.services.sessions.delete(console.stored().id)
    done = finish_step_up(console, start)
    assert location_error(done) == "state_invalid"


def test_a_step_up_state_works_once_and_only_for_the_browser_that_started_it(console: Console) -> None:
    console.sign_in()
    start = start_step_up(console)
    callback = console.idp.authorize(start.headers["location"], auth_time=int(console.clock()))
    console.client.cookies.delete(LOGIN_COOKIE)  # another browser: no login cookie
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "state_invalid"
    again = start_step_up(console)
    first = finish_step_up(console, again)
    assert first.headers["location"].endswith("stepup=ok")
    replay = console.client.get("/auth/callback", params=console.idp.authorize(again.headers["location"], auth_time=int(console.clock())), follow_redirects=False)
    assert location_error(replay) == "state_invalid"  # the state was used up


def test_step_up_is_not_found_when_it_is_off(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    with build(idp, clock, static_dir, settings=settings_for(idp, static_dir, step_up={"enabled": False})) as console:
        console.sign_in()
        assert start_step_up(console).status_code == 404


def test_step_up_starts_share_the_sign_in_rate_limit(console: Console) -> None:
    console.sign_in()
    codes = [start_step_up(console).status_code for _ in range(LOGIN_BURST + 3)]
    assert codes[0] == 302 and codes[-1] == 429
    assert console.client.get("/auth/step-up", follow_redirects=False).headers.get("retry-after") is not None


def test_the_step_up_redirects_never_carry_the_code_state_or_a_token(console: Console) -> None:
    console.sign_in()
    start = start_step_up(console)
    done = finish_step_up(console, start)
    stored = console.stored()
    for secret in (stored.access_token, stored.refresh_token, stored.id_token, stored.csrf_token, stored.id):
        assert secret and secret not in done.headers["location"] and secret not in str(done.headers)
    assert "code=" not in done.headers["location"] and "state=" not in done.headers["location"]


def test_every_outcome_of_a_step_up_is_one_of_the_codes_the_spa_knows(console: Console) -> None:
    console.sign_in()

    def result_of(done: httpx2.Response) -> str:
        values = parse_qs(urlsplit(done.headers["location"]).query)["stepup"]
        assert len(values) == 1 and values[0] in STEP_UP_RESULTS
        return values[0]

    seen = {result_of(finish_step_up(console, start_step_up(console)))}
    seen.add(result_of(finish_step_up(console, start_step_up(console), sub="mallory")))
    for error in ("access_denied", "login_required"):
        state = parse_qs(urlsplit(start_step_up(console).headers["location"]).query)["state"][0]
        seen.add(result_of(console.client.get("/auth/callback", params={"error": error, "state": state}, follow_redirects=False)))
    start = start_step_up(console)
    console.idp.available = False
    seen.add(result_of(finish_step_up(console, start)))
    assert seen == set(STEP_UP_RESULTS)


def test_the_result_code_replaces_any_stepup_already_in_the_return_path() -> None:
    assert with_step_up_result("/x?stepup=ok&a=1#f", "step_up_failed") == "/x?a=1&stepup=step_up_failed#f"
    assert with_step_up_result("/x?stepup=ok&stepup=step_up_failed", "ok") == "/x?stepup=ok"
    assert with_step_up_result("/x?step%75p=ok&b=2&stepup", "access_denied") == "/x?b=2&stepup=access_denied"
    assert with_step_up_result("/x?stepups=1", "ok") == "/x?stepups=1&stepup=ok"
    assert with_step_up_result("/x", "ok") == "/x?stepup=ok" and with_step_up_result("/x#top", "ok") == "/x?stepup=ok#top"
    with pytest.raises(ValueError):
        with_step_up_result("/x", "<script>")


def test_a_return_path_that_claims_a_result_gets_only_the_real_one(console: Console) -> None:
    console.sign_in()
    start = start_step_up(console, "/sets/prod/configuration/policy?stepup=ok&tab=1")
    console.idp.id_overrides = {"aud": "someone-else"}
    done = finish_step_up(console, start)
    assert done.headers["location"] == "/sets/prod/configuration/policy?tab=1&stepup=step_up_failed"


@pytest.mark.parametrize("delta, result", [(-60, "ok"), (-61, "step_up_failed"), (30, "ok"), (31, "step_up_failed")])
def test_the_auth_time_window_edges_of_a_step_up(console: Console, delta: int, result: str) -> None:
    console.sign_in()
    done = finish_step_up(console, start_step_up(console), auth_time=int(console.clock()) + delta)
    assert done.headers["location"] == RETURN + f"?stepup={result}"


def test_a_step_up_that_cannot_start_because_the_idp_is_down_says_so(console: Console, monkeypatch: pytest.MonkeyPatch) -> None:
    console.sign_in()

    async def down(**_: Any) -> str:  # the discovery document is cached after sign-in, so the outage is injected here
        raise IdpUnavailable

    monkeypatch.setattr(console.services.oidc, "authorization_url", down)
    done = start_step_up(console)
    assert done.status_code == 302 and done.headers["location"] == RETURN + "?stepup=idp_unavailable"
    assert console.session()["subject"] == "alice"


def test_a_step_up_whose_token_call_is_rejected_or_token_is_invalid_fails_without_changing_the_session(console: Console) -> None:
    console.sign_in()
    console.clock.advance(700)
    stepped = console.stored().stepped_up_at
    start = start_step_up(console)
    done = console.client.get("/auth/callback", params={"code": "not-a-code", "state": parse_qs(urlsplit(start.headers["location"]).query)["state"][0]}, follow_redirects=False)
    assert done.headers["location"] == RETURN + "?stepup=step_up_failed"
    console.idp.id_overrides = {"aud": "someone-else"}
    assert finish_step_up(console, start_step_up(console)).headers["location"] == RETURN + "?stepup=step_up_failed"
    assert console.stored().stepped_up_at == stepped


def test_an_idp_error_without_the_matching_login_cookie_is_a_plain_sign_in_error(console: Console) -> None:
    console.sign_in()
    state = parse_qs(urlsplit(start_step_up(console).headers["location"]).query)["state"][0]
    console.client.cookies.delete(LOGIN_COOKIE)
    console.client.cookies.set(LOGIN_COOKIE, "some-other-browsers-value")
    done = console.client.get("/auth/callback", params={"error": "access_denied", "state": state}, follow_redirects=False)
    assert done.status_code == 302 and done.headers["location"] == "/signin?error=access_denied"
    console.client.cookies.delete(LOGIN_COOKIE)
    state = parse_qs(urlsplit(start_step_up(console).headers["location"]).query)["state"][0]
    console.client.cookies.delete(LOGIN_COOKIE)
    done = console.client.get("/auth/callback", params={"error": "access_denied", "state": state}, follow_redirects=False)
    assert done.headers["location"] == "/signin?error=access_denied"


def test_a_step_up_state_does_not_work_with_another_browsers_login_cookie(console: Console) -> None:
    console.sign_in()
    start = start_step_up(console)
    callback = console.idp.authorize(start.headers["location"], auth_time=int(console.clock()))
    console.client.cookies.delete(LOGIN_COOKIE)
    console.client.cookies.set(LOGIN_COOKIE, "some-other-browsers-value")
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "state_invalid"
    assert console.stored().stepped_up_at == console.clock()  # unchanged: it was stepped up at sign-in already


def test_step_up_and_sign_in_starts_draw_on_the_same_rate_limit(console: Console) -> None:
    console.sign_in()
    codes = [start_step_up(console).status_code for _ in range(LOGIN_BURST + 3)]
    assert codes[-1] == 429
    assert console.client.get("/auth/login", follow_redirects=False).status_code == 429


def test_a_session_that_ends_while_the_person_is_at_the_idp_is_not_told_ok(console: Console, monkeypatch: pytest.MonkeyPatch) -> None:
    console.sign_in()
    start = start_step_up(console)
    original = console.services.oidc.exchange_code
    session_id = console.stored().id

    async def exchange_then_end_the_session(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        console.services.sessions.delete(session_id)  # a logout in another tab, an eviction or the idle limit
        return result

    monkeypatch.setattr(console.services.oidc, "exchange_code", exchange_then_end_the_session)
    assert location_error(finish_step_up(console, start)) == "state_invalid"


def test_the_step_up_log_lines_name_the_person_and_nothing_secret(console: Console, capfd: pytest.CaptureFixture[str]) -> None:
    console.sign_in()
    capfd.readouterr()
    finish_step_up(console, start_step_up(console))
    finish_step_up(console, start_step_up(console), sub="mallory")
    lines = [json.loads(line) for line in capfd.readouterr().err.splitlines() if line.startswith("{")]
    done = [line for line in lines if line["event"] == "step_up"]
    failed = [line for line in lines if line["event"] == "step_up_failed"]
    assert [(d["subject"], d["code"]) for d in done] == [("alice", "ok")]
    assert [(f["subject"], f["code"], f["reason"]) for f in failed] == [("alice", "step_up_failed", "subject_mismatch")]
    stored = console.stored()
    text = json.dumps(lines)
    assert all(secret not in text for secret in (stored.access_token, stored.csrf_token, stored.id, "mallory"))


# --- what a sign-in counts for --------------------------------------------------------------------------

NOW = 1_700_000_000  # the fake clock at the start


def test_a_sign_in_with_a_just_made_authentication_counts_as_a_step_up(console: Console) -> None:
    console.sign_in()
    assert console.stored().stepped_up_at == console.clock()
    assert console.session()["step_up_until"] == "2023-11-14T22:23:20Z"


@pytest.mark.parametrize("auth_time", [NOW - 30, NOW, NOW + 30])
def test_the_edges_of_a_recent_authentication_still_count(console: Console, auth_time: int) -> None:
    console.sign_in(auth_time=auth_time)
    assert console.stored().stepped_up_at == console.clock()


@pytest.mark.parametrize("auth_time", [NOW - 31, NOW - 61, NOW - 3600, NOW + 31, NOW + 3600])
def test_a_sign_in_that_reuses_an_old_or_future_authentication_is_signed_in_but_not_stepped_up(console: Console, auth_time: int) -> None:
    assert console.sign_in(auth_time=auth_time).headers["location"] == "/"
    assert console.stored().stepped_up_at == 0.0
    info = console.session()
    assert info["subject"] == "alice"  # still signed in
    assert info["step_up_until"] == "1970-01-01T00:10:00Z"  # no window is claimed: it ended long ago


@pytest.mark.parametrize("value", [None, "1700000000", 1_700_000_000.5, True, False, [NOW], {"t": NOW}])
def test_a_sign_in_without_a_usable_auth_time_is_signed_in_but_not_stepped_up(console: Console, value: Any) -> None:
    console.idp.id_overrides = {"auth_time": value}  # None removes the claim
    assert console.sign_in().headers["location"] == "/"
    assert console.stored().stepped_up_at == 0.0
    assert console.session()["subject"] == "alice"


def test_a_session_that_is_not_stepped_up_can_step_up(console: Console) -> None:
    console.sign_in(auth_time=NOW - 3600)
    done = finish_step_up(console, start_step_up(console))
    assert done.headers["location"] == RETURN + "?stepup=ok"
    assert console.stored().stepped_up_at == console.clock()


def test_with_step_up_off_the_session_end_is_reported_whatever_the_auth_time(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    with build(idp, clock, static_dir, settings=settings_for(idp, static_dir, step_up={"enabled": False})) as console:
        console.sign_in(auth_time=NOW - 3600)
        info = console.session()
        assert info["step_up_until"] == info["expires_at"]


@pytest.mark.parametrize("seconds_before_request, counts", [(29, True), (30, True), (31, False), (59, False)])
def test_an_authentication_from_before_the_sign_in_request_does_not_count(console: Console, seconds_before_request: int, counts: bool) -> None:
    """Under a minute old, but older than the request: a single sign-on session someone else made, not a login the person did for this request."""
    login = console.client.get("/auth/login", follow_redirects=False)
    console.clock.advance(5)  # the person types a password at the IdP
    callback = console.idp.authorize(login.headers["location"], auth_time=NOW - seconds_before_request)
    assert console.client.get("/auth/callback", params=callback, follow_redirects=False).headers["location"] == "/"
    assert (console.stored().stepped_up_at != 0.0) is counts
    assert console.session()["subject"] == "alice"


def test_an_authentication_after_the_request_started_counts_whatever_it_took(console: Console) -> None:
    login = console.client.get("/auth/login", follow_redirects=False)
    console.clock.advance(40)
    callback = console.idp.authorize(login.headers["location"], auth_time=NOW + 20)  # 20 s after the request, 20 s before the callback
    console.client.get("/auth/callback", params=callback, follow_redirects=False)
    assert console.stored().stepped_up_at == console.clock()
