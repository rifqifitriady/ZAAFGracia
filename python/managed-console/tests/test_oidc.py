from __future__ import annotations

import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fake_idp import CLIENT_ID, FakeIdp, SigningKey, sign_token
from oidc_support import REDIRECT, VERIFIER, hand_clocked, make, run, sign_in

from zaaf_console_managed.oidc import IdpRejected, IdpUnavailable, IdTokenInvalid, pkce_challenge
from zaaf_console_managed.settings import OidcSettings


def test_authorization_url_carries_pkce_and_extras(idp: FakeIdp) -> None:
    client = make(idp, extra={"audience": "gateway-control"})
    url = run(client.authorization_url(state="st", nonce="nn", challenge="ch"))
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == idp.issuer + "/authorize"
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert query == {
        "audience": "gateway-control", "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT,
        "scope": "openid offline_access", "state": "st", "nonce": "nn", "code_challenge": "ch", "code_challenge_method": "S256",
    }


def test_public_client_sign_in(idp: FakeIdp) -> None:
    tokens, identity = run(sign_in(make(idp), idp, sub="alice", preferred_username="Alice A", email="a@example.com"))
    assert (identity.subject, identity.display) == ("alice", "Alice A")
    assert tokens.refresh_token and tokens.id_token and tokens.access_token
    assert "client_id" in idp.token_calls[0] and "code_verifier" in idp.token_calls[0]
    assert tokens.access_expires_at > time.time() + 3000
    assert tokens.access_token not in repr(tokens) and (tokens.refresh_token or "") not in repr(tokens)


def test_confidential_client_uses_basic_authentication(test_ca, rsa_key) -> None:  # noqa: ANN001
    idp = FakeIdp(test_ca, rsa_key, secret="s3cret")
    try:
        _, identity = run(sign_in(make(idp, secret="s3cret"), idp))
        assert identity.subject == "alice"
        assert "client_id" not in idp.token_calls[0]
        with pytest.raises(IdpRejected):
            run(sign_in(make(idp, secret="wrong"), idp))
    finally:
        idp.stop()


def test_display_falls_back_and_is_cleaned(idp: FakeIdp) -> None:
    client = make(idp)
    assert run(sign_in(client, idp, sub="bob", email="bob@example.com"))[1].display == "bob@example.com"
    assert run(sign_in(client, idp, sub="carol"))[1].display == "carol"
    hostile = "a\x00b‮c" + "x" * 300
    display = run(sign_in(client, idp, sub="dave", preferred_username=hostile))[1].display
    assert display.startswith("a�b�c") and len(display) == 128


def test_auth_time_is_read_when_it_is_an_integer(idp: FakeIdp) -> None:
    assert run(sign_in(make(idp), idp, auth_time=1234))[1].auth_time == 1234
    idp.id_overrides = {"auth_time": "soon"}
    assert run(sign_in(make(idp), idp))[1].auth_time is None


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"nonce": "other"}, "nonce_mismatch"),
        ({"nonce": None}, "nonce_mismatch"),
        ({"iss": "https://evil.example.com"}, "InvalidIssuerError"),
        ({"aud": "someone-else"}, "InvalidAudienceError"),
        ({"aud": [CLIENT_ID, "other"]}, "azp_mismatch"),
        ({"exp": 1}, "ExpiredSignatureError"),
        ({"sub": None}, "MissingRequiredClaimError"),
        ({"iat": None}, "MissingRequiredClaimError"),
        ({"iat": int(time.time()) + 3600}, "ImmatureSignatureError"),
    ],
)
def test_id_token_tampering_is_refused(idp: FakeIdp, overrides: dict[str, Any], reason: str) -> None:
    idp.id_overrides = overrides
    with pytest.raises(IdTokenInvalid) as caught:
        run(sign_in(make(idp), idp))
    assert caught.value.reason == reason


def test_azp_is_accepted_when_it_names_the_client(idp: FakeIdp) -> None:
    idp.id_overrides = {"aud": [CLIENT_ID, "other"], "azp": CLIENT_ID}
    assert run(sign_in(make(idp), idp))[1].subject == "alice"


@pytest.mark.parametrize(
    "header, reason",
    [
        ({"alg": "none"}, "alg_not_allowed"),
        ({"alg": "None"}, "alg_not_allowed"),
        ({"alg": "HS256"}, "alg_not_allowed"),
        ({"alg": "PS256"}, "alg_not_allowed"),
        ({"alg": None}, "alg_not_allowed"),
        ({"kid": None}, "alg_not_allowed"),
        ({"kid": ""}, "alg_not_allowed"),
        ({"crit": ["x"]}, "malformed"),  # PyJWT refuses a crit header while it parses the header
        ({"kid": "unknown"}, "unknown_kid"),
    ],
)
def test_id_token_header_tampering_is_refused(idp: FakeIdp, header: dict[str, Any], reason: str) -> None:
    idp.id_header = header
    with pytest.raises(IdTokenInvalid) as caught:
        run(sign_in(make(idp), idp))
    assert caught.value.reason == reason


def test_id_token_signed_by_another_key_is_refused(idp: FakeIdp) -> None:
    client = make(idp)
    now = int(time.time())
    forged = sign_token(
        {"alg": "RS256", "kid": "rsa-1", "typ": "JWT"},
        {"iss": idp.issuer, "aud": CLIENT_ID, "sub": "mallory", "iat": now, "exp": now + 300, "nonce": "nn"},
        SigningKey("rsa-1", "RS256"),
    )
    with pytest.raises(IdTokenInvalid) as caught:
        run(client.verify_id_token(forged, "nn"))
    assert caught.value.reason == "InvalidSignatureError"


def test_a_rotated_key_is_picked_up_on_an_unknown_kid(idp: FakeIdp) -> None:
    client = make(idp)
    run(sign_in(client, idp))
    idp.key = SigningKey("rsa-2", "RS256")
    client._last_attempt = None  # noqa: SLF001 - the 30 s fetch limit is not what this test is about
    assert run(sign_in(client, idp))[1].subject == "alice"


def test_wrong_verifier_and_replayed_code_are_rejected(idp: FakeIdp) -> None:
    client = make(idp)
    url = run(client.authorization_url(state="st", nonce="nn", challenge=pkce_challenge(VERIFIER)))
    code = idp.authorize(url)["code"]
    with pytest.raises(IdpRejected):
        run(client.exchange_code(code, "w" * 64, "nn"))
    code = idp.authorize(url)["code"]
    run(client.exchange_code(code, VERIFIER, "nn"))
    with pytest.raises(IdpRejected):
        run(client.exchange_code(code, VERIFIER, "nn"))


def test_refresh_rotates_and_rejection_is_reported(idp: FakeIdp) -> None:
    client = make(idp)
    tokens, _ = run(sign_in(client, idp))
    assert tokens.refresh_token is not None
    renewed = run(client.refresh(tokens.refresh_token))
    assert renewed.refresh_token not in (None, tokens.refresh_token)
    assert renewed.id_token is None
    with pytest.raises(IdpRejected):
        run(client.refresh(tokens.refresh_token))  # the old one was used
    idp.fail_refresh = True
    with pytest.raises(IdpRejected):
        run(client.refresh(renewed.refresh_token or ""))


def test_unavailable_idp_is_reported_not_rejected(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    idp.available = False
    with pytest.raises(IdpUnavailable):
        run(client.authorization_url(state="s", nonce="n", challenge="c"))
    assert run(client.ensure_ready()) is False
    fetched = idp.requests["/.well-known/openid-configuration"]
    idp.available = True
    assert run(client.ensure_ready()) is False  # at most one fetch per 30 s
    assert idp.requests["/.well-known/openid-configuration"] == fetched
    ticker.advance(31)  # the 30 s limit applies to the keys and to discovery alike
    assert run(client.ensure_ready()) is True


def test_discovery_with_the_wrong_issuer_is_unusable(idp: FakeIdp) -> None:
    client = make(idp)
    client._settings = OidcSettings(**{**client._settings.__dict__, "issuer": idp.issuer + "/other"})  # noqa: SLF001
    with pytest.raises(IdpUnavailable):
        run(client.discovery())


def test_end_session_url(idp: FakeIdp) -> None:
    url = run(make(idp).end_session_url("the.id.token"))
    assert url is not None
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert parts.path == "/logout"
    assert query == {"post_logout_redirect_uri": "https://console.example.com/", "client_id": CLIENT_ID, "id_token_hint": "the.id.token"}
    idp.end_session = False
    assert run(make(idp).end_session_url("x")) is None


def test_a_step_up_authorization_url_asks_for_a_fresh_login(idp: FakeIdp) -> None:
    client = make(idp)
    plain = {k: v[0] for k, v in parse_qs(urlsplit(run(client.authorization_url(state="st", nonce="nn", challenge="ch"))).query).items()}
    stepped = {k: v[0] for k, v in parse_qs(urlsplit(run(client.authorization_url(state="st", nonce="nn", challenge="ch", step_up=True))).query).items()}
    assert "prompt" not in plain and "max_age" not in plain
    assert stepped["prompt"] == "login" and stepped["max_age"] == "0"
    assert {k: v for k, v in stepped.items() if k not in ("prompt", "max_age")} == plain
