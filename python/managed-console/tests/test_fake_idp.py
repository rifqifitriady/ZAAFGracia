"""The browser endpoints of the fake IdP (`GET /authorize`, `GET /logout`) that a real browser, driven by
Playwright, talks to. They must behave like the IdP the console server was written against: the same
checks as `FakeIdp.authorize`, a code that the token endpoint accepts, and an error redirect."""

from __future__ import annotations

import base64
import hashlib
import json
import ssl
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import pytest
from fake_idp import CLIENT_ID, FakeIdp, b64url

REDIRECT = "http://127.0.0.1:8095/auth/callback"
VERIFIER = "v" * 64


def authorize_query(**overrides: str) -> dict[str, str]:
    query = {
        "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT, "scope": "openid", "state": "st-1",
        "nonce": "nn-1", "code_challenge": b64url(hashlib.sha256(VERIFIER.encode()).digest()), "code_challenge_method": "S256",
    }
    query.update(overrides)
    return query


def browser_get(idp: FakeIdp, path: str, query: dict[str, str] | None = None) -> httpx2.Response:
    url = idp.issuer + path + (("?" + urlencode(query)) if query else "")
    with httpx2.Client(verify=ssl.create_default_context(cafile=str(idp.ca_file)), trust_env=False) as client:
        return client.get(url, follow_redirects=False)


def redirect_query(response: httpx2.Response) -> dict[str, str]:
    assert response.status_code == 302
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}


def test_authorize_signs_the_chosen_user_in_and_redirects_with_a_code_the_token_endpoint_accepts(idp: FakeIdp) -> None:
    idp.login_as = "vera"
    response = browser_get(idp, "/authorize", authorize_query())
    assert response.headers["location"].startswith(REDIRECT + "?")
    query = redirect_query(response)
    assert query["state"] == "st-1" and set(query) == {"code", "state"}
    status, body = idp.token(
        {"grant_type": "authorization_code", "client_id": CLIENT_ID, "code": query["code"], "redirect_uri": REDIRECT, "code_verifier": VERIFIER},
        None,
    )
    assert status == 200 and body["id_token"].count(".") == 2


def test_the_id_token_of_a_browser_sign_in_carries_the_nonce_and_the_subject(idp: FakeIdp) -> None:
    idp.login_as = "ed"
    query = redirect_query(browser_get(idp, "/authorize", authorize_query()))
    _, body = idp.token({"grant_type": "authorization_code", "client_id": CLIENT_ID, "code": query["code"], "redirect_uri": REDIRECT,
                         "code_verifier": VERIFIER}, None)
    payload = body["id_token"].split(".")[1]
    claims: dict[str, Any] = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert claims["sub"] == "ed" and claims["nonce"] == "nn-1" and claims["aud"] == CLIENT_ID


def test_deny_redirects_with_the_error_and_the_state_and_no_code(idp: FakeIdp) -> None:
    idp.login_as = "vera"
    idp.deny = "access_denied"
    query = redirect_query(browser_get(idp, "/authorize", authorize_query()))
    assert query == {"error": "access_denied", "state": "st-1"}
    idp.deny = "login_required"
    assert redirect_query(browser_get(idp, "/authorize", authorize_query()))["error"] == "login_required"


def test_the_browser_pages_still_answer_while_the_token_and_discovery_endpoints_are_down(idp: FakeIdp) -> None:
    idp.login_as = "vera"
    idp.available = False
    assert redirect_query(browser_get(idp, "/authorize", authorize_query()))["state"] == "st-1"
    assert browser_get(idp, "/logout", {"post_logout_redirect_uri": REDIRECT}).status_code == 302
    assert browser_get(idp, "/.well-known/openid-configuration").status_code == 503
    assert browser_get(idp, "/jwks").status_code == 503


def test_a_redirect_uri_that_has_a_query_gets_the_answer_appended_with_an_ampersand(idp: FakeIdp) -> None:
    idp.login_as = "vera"
    response = browser_get(idp, "/authorize", authorize_query(redirect_uri=REDIRECT + "?tenant=a"))
    parts = urlsplit(response.headers["location"])
    assert parts.path == "/auth/callback" and set(parse_qs(parts.query)) == {"tenant", "code", "state"}


def test_without_a_chosen_user_and_without_a_denial_the_authorize_request_is_refused(idp: FakeIdp) -> None:
    assert browser_get(idp, "/authorize", authorize_query()).status_code == 400


@pytest.mark.parametrize("change", [
    {"response_type": "token"}, {"code_challenge_method": "plain"}, {"client_id": "someone-else"}, {"state": ""}, {"nonce": ""},
])
def test_a_malformed_authorize_request_is_a_400_not_a_sign_in(idp: FakeIdp, change: dict[str, str]) -> None:
    idp.login_as = "vera"
    assert browser_get(idp, "/authorize", authorize_query(**change)).status_code == 400
    assert not idp._codes  # noqa: SLF001


def test_a_missing_parameter_is_a_400(idp: FakeIdp) -> None:
    idp.login_as = "vera"
    query = authorize_query()
    del query["code_challenge"]
    assert browser_get(idp, "/authorize", query).status_code == 400


def test_logout_redirects_to_the_post_logout_uri_with_its_state(idp: FakeIdp) -> None:
    target = "http://127.0.0.1:8095/"
    response = browser_get(idp, "/logout", {"id_token_hint": "x.y.z", "post_logout_redirect_uri": target})
    assert response.status_code == 302 and response.headers["location"] == target
    assert browser_get(idp, "/logout").status_code == 200


def test_the_existing_programmatic_authorize_is_unchanged(idp: FakeIdp) -> None:
    url = idp.issuer + "/authorize?" + urlencode(authorize_query())
    callback = idp.authorize(url, sub="alice")
    assert set(callback) == {"code", "state"} and callback["state"] == "st-1"


def id_token_claims(idp: FakeIdp, query: dict[str, str]) -> dict[str, Any]:
    _, body = idp.token({"grant_type": "authorization_code", "client_id": CLIENT_ID, "code": query["code"], "redirect_uri": REDIRECT,
                         "code_verifier": VERIFIER}, None)
    payload = body["id_token"].split(".")[1]
    claims: dict[str, Any] = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return claims


def test_the_auth_time_of_a_browser_sign_in_is_shifted_by_the_offset(idp: FakeIdp) -> None:
    idp.login_as = "adm"
    idp.auth_time_now = lambda: 1_800_000_000.0
    plain = id_token_claims(idp, redirect_query(browser_get(idp, "/authorize", authorize_query())))
    assert plain["auth_time"] == 1_800_000_000
    idp.auth_time_offset = -300
    old = id_token_claims(idp, redirect_query(browser_get(idp, "/authorize", authorize_query())))
    assert old["auth_time"] == 1_800_000_000 - 300
    idp.auth_time_offset = 0
    again = id_token_claims(idp, redirect_query(browser_get(idp, "/authorize", authorize_query())))
    assert again["auth_time"] == 1_800_000_000


def test_the_prompt_and_max_age_of_each_browser_authorize_request_are_recorded_in_order(idp: FakeIdp) -> None:
    idp.login_as = "adm"
    assert idp.queries == []
    browser_get(idp, "/authorize", authorize_query())
    browser_get(idp, "/authorize", authorize_query(prompt="login", max_age="0"))
    browser_get(idp, "/authorize", authorize_query(prompt="login"))
    assert idp.queries == [{}, {"prompt": "login", "max_age": "0"}, {"prompt": "login"}]
    # A refused request (no user chosen) is not a sign-in and is not recorded.
    idp.login_as = None
    assert browser_get(idp, "/authorize", authorize_query(prompt="login")).status_code == 400
    assert len(idp.queries) == 3
