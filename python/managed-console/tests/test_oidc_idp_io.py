"""What the OIDC client does with the IdP's answers: discovery, the token endpoint, size caps, TLS,
timeouts, redirects and what reaches the log (spec §5.2, §17.3, §18)."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fake_idp import CLIENT_ID, FakeIdp
from oidc_support import REDIRECT, VERIFIER, hand_clocked, make, other_ca, run, sign_in

from zaaf_console_managed import oidc
from zaaf_console_managed.oidc import IdpRejected, IdpUnavailable, IdTokenInvalid, OidcClient, pkce_challenge

DISCOVERY = "/.well-known/openid-configuration"


def padded_to(document: dict[str, Any], size: int) -> bytes:
    """`document` as JSON padded with an extra string member to exactly `size` bytes."""
    base = len(json.dumps({**document, "pad": ""}).encode())
    return json.dumps({**document, "pad": "x" * (size - base)}).encode()


def good_discovery(idp: FakeIdp) -> dict[str, Any]:
    return {"issuer": idp.issuer, "authorization_endpoint": idp.issuer + "/authorize",
            "token_endpoint": idp.issuer + "/token", "jwks_uri": idp.issuer + "/jwks"}


# --- discovery ----------------------------------------------------------------------------------------


def test_discovery_is_capped_at_64_kib(idp: FakeIdp) -> None:
    idp.raw[DISCOVERY] = (200, padded_to(good_discovery(idp), oidc.DISCOVERY_CAP_BYTES + 1), {})
    with pytest.raises(IdpUnavailable):
        run(make(idp).discovery())
    idp.raw[DISCOVERY] = (200, padded_to(good_discovery(idp), oidc.DISCOVERY_CAP_BYTES), {})
    assert run(make(idp).discovery()).token_endpoint == idp.issuer + "/token"


def test_an_oversized_discovery_is_not_buffered_beyond_the_cap(idp: FakeIdp) -> None:
    idp.raw[DISCOVERY] = (200, b"x" * (4 * 1024 * 1024), {})  # 64 times the cap
    started = time.monotonic()
    with pytest.raises(IdpUnavailable):
        run(make(idp).discovery())
    assert time.monotonic() - started < 3


@pytest.mark.parametrize(
    "status, body",
    [
        (404, b"{}"), (500, b"{}"), (204, b""), (200, b""), (200, b"not json"), (200, b"[]"), (200, b'"text"'), (200, b"null"),
        (200, b"\xff\xfe"), (200, b"[" * 100_000), (200, b'{"issuer": '),
    ],
)
def test_discovery_that_is_not_a_json_object_is_unusable(idp: FakeIdp, status: int, body: bytes) -> None:
    idp.raw[DISCOVERY] = (status, body, {})
    with pytest.raises(IdpUnavailable):
        run(make(idp).discovery())


@pytest.mark.parametrize("field", ["authorization_endpoint", "token_endpoint", "jwks_uri", "end_session_endpoint"])
@pytest.mark.parametrize(
    "value",
    [
        "http://127.0.0.1/x", "/relative", "javascript:alert(1)", "ftp://127.0.0.1/x", "https://", "https:///x",
        "https://127.0.0.1/x#frag", "https://127.0.0.1/a b", "https://127.0.0.1/a\nb", "https://127.0.0.1/a\x7fb", "https://user@127.0.0.1/x",
        "https://user:pw@127.0.0.1/x", "https://:pw@127.0.0.1/x", "https://@127.0.0.1/x", "https://[::1/x", 7, ["https://127.0.0.1/"], "",
    ],
)
def test_discovery_endpoints_must_be_https_urls(idp: FakeIdp, field: str, value: Any) -> None:
    idp.discovery_overrides = {field: value}
    with pytest.raises(IdpUnavailable):
        run(make(idp).discovery())


@pytest.mark.parametrize("field", ["authorization_endpoint", "token_endpoint", "jwks_uri"])
def test_discovery_without_a_required_endpoint_is_unusable(idp: FakeIdp, field: str) -> None:
    idp.discovery_overrides = {field: None}
    with pytest.raises(IdpUnavailable):
        run(make(idp).discovery())


def test_discovery_from_another_issuer_is_unusable(idp: FakeIdp) -> None:
    for issuer in ("https://evil.example.com", idp.issuer + "/", idp.issuer.upper(), None, 7):
        idp.discovery_overrides = {"issuer": issuer}
        with pytest.raises(IdpUnavailable):
            run(make(idp).discovery())


def test_discovery_without_end_session_endpoint_is_fine(idp: FakeIdp) -> None:
    idp.discovery_overrides = {"end_session_endpoint": None}
    assert run(make(idp).discovery()).end_session_endpoint is None


def test_redirects_are_not_followed(idp: FakeIdp) -> None:
    idp.raw[DISCOVERY] = (302, b"", {"Location": idp.issuer + "/elsewhere"})
    idp.raw["/elsewhere"] = (200, json.dumps(good_discovery(idp)).encode(), {})
    with pytest.raises(IdpUnavailable):
        run(make(idp).discovery())
    assert idp.requests["/elsewhere"] == 0


def test_a_redirecting_token_endpoint_is_not_followed(idp: FakeIdp) -> None:
    client = make(idp)
    url = run(client.authorization_url(state="s", nonce="nn", challenge=pkce_challenge("v" * 64)))
    code = idp.authorize(url)["code"]
    idp.raw["/token"] = (307, b"", {"Location": idp.issuer + "/elsewhere"})
    idp.raw["/elsewhere"] = (200, b"{}", {})
    with pytest.raises(IdpUnavailable):
        run(client.exchange_code(code, "v" * 64, "nn"))
    assert idp.requests["/elsewhere"] == 0


def test_discovery_is_cached_for_an_hour_then_fetched_again(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    run(client.discovery())
    run(client.discovery())
    assert idp.requests[DISCOVERY] == 1
    ticker.advance(3599)
    run(client.discovery())
    assert idp.requests[DISCOVERY] == 1
    ticker.advance(2)
    run(client.discovery())
    assert idp.requests[DISCOVERY] == 2


def test_an_endpoint_that_changed_is_used_after_the_refetch(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    run(client.authorization_url(state="s", nonce="n", challenge="c"))
    idp.discovery_overrides = {"authorization_endpoint": idp.issuer + "/authorize2"}
    ticker.advance(3601)
    assert urlsplit(run(client.authorization_url(state="s", nonce="n", challenge="c"))).path == "/authorize2"


# --- discovery when the IdP is in trouble -----------------------------------------------------------------


def break_discovery(idp: FakeIdp) -> None:
    idp.raw[DISCOVERY] = (503, b"{}", {})  # the token endpoint and the keys keep working


def test_a_failed_refetch_keeps_serving_the_old_document_for_fifteen_more_minutes(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    first = run(client.discovery())
    ticker.advance(3601)
    break_discovery(idp)
    assert run(client.discovery()) is first
    assert idp.requests[DISCOVERY] == 2
    ticker.advance(3600 + 899 - 3601)  # 899 s past the hour
    assert run(client.discovery()) is first
    ticker.advance(2)  # 901 s past the hour: the grace is over
    with pytest.raises(IdpUnavailable):
        run(client.discovery())


def test_refresh_and_the_authorization_url_work_from_the_old_document(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    tokens, _ = exchange(idp, client)
    ticker.advance(3700)
    break_discovery(idp)
    assert run(client.refresh(tokens.refresh_token or "")).access_token
    assert urlsplit(run(client.authorization_url(state="s", nonce="n", challenge="c"))).path == "/authorize"
    assert run(client.end_session_url("hint")) is not None
    assert idp.requests[DISCOVERY] == 2  # one failed refetch, then the cool-down served the rest


def test_the_old_document_is_replaced_as_soon_as_the_idp_answers_again(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    run(client.discovery())
    ticker.advance(3601)
    break_discovery(idp)
    run(client.discovery())
    del idp.raw[DISCOVERY]
    idp.discovery_overrides = {"authorization_endpoint": idp.issuer + "/authorize2"}
    ticker.advance(29)
    assert run(client.discovery()).authorization_endpoint.endswith("/authorize")  # still cooling down
    ticker.advance(2)
    assert run(client.discovery()).authorization_endpoint.endswith("/authorize2")
    ticker.advance(100)
    run(client.discovery())
    assert idp.requests[DISCOVERY] == 3  # and the new document is good for an hour again


def test_failed_fetches_are_limited_to_one_per_thirty_seconds(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    break_discovery(idp)
    for _ in range(6):
        with pytest.raises(IdpUnavailable) as caught:
            run(client.authorization_url(state="s", nonce="n", challenge="c"))
        assert str(caught.value) == "status"  # the cool-down repeats the real reason
    assert idp.requests[DISCOVERY] == 1
    ticker.advance(29)
    with pytest.raises(IdpUnavailable):
        run(client.discovery())
    assert idp.requests[DISCOVERY] == 1
    ticker.advance(2)
    with pytest.raises(IdpUnavailable):
        run(client.discovery())
    assert idp.requests[DISCOVERY] == 2
    del idp.raw[DISCOVERY]
    ticker.advance(31)
    assert run(client.discovery()).token_endpoint == idp.issuer + "/token"


def test_a_bad_document_is_cooled_down_too(idp: FakeIdp) -> None:
    client = make(idp)
    idp.discovery_overrides = {"issuer": "https://evil.example.com"}
    for _ in range(3):
        with pytest.raises(IdpUnavailable):
            run(client.discovery())
    assert idp.requests[DISCOVERY] == 1


def test_concurrent_callers_make_one_fetch(idp: FakeIdp) -> None:
    idp.delay = 0.2
    client = make(idp)

    async def many() -> list[Any]:
        return list(await asyncio.gather(*(client.discovery() for _ in range(8))))

    documents = run(many())
    assert idp.requests[DISCOVERY] == 1
    assert all(document is documents[0] for document in documents)


def test_concurrent_callers_during_an_outage_make_one_fetch(idp: FakeIdp) -> None:
    idp.available = False
    idp.delay = 0.2
    client = make(idp)

    async def many() -> list[BaseException | Any]:
        return await asyncio.gather(*(client.authorization_url(state="s", nonce="n", challenge="c") for _ in range(8)), return_exceptions=True)

    results = run(many())
    assert all(isinstance(result, IdpUnavailable) for result in results)
    assert idp.requests[DISCOVERY] == 1


def test_concurrent_refetches_of_an_expired_document_make_one_fetch_and_serve_the_old_one_when_it_fails(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    first = run(client.discovery())
    ticker.advance(3601)
    break_discovery(idp)
    idp.delay = 0.2

    async def many() -> list[Any]:
        return list(await asyncio.gather(*(client.discovery() for _ in range(8))))

    assert all(document is first for document in run(many()))
    assert idp.requests[DISCOVERY] == 2


def test_serving_the_old_document_is_logged_with_a_fixed_reason(idp: FakeIdp, capsys: pytest.CaptureFixture[str]) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    run(client.discovery())
    ticker.advance(3601)
    break_discovery(idp)
    run(client.discovery())
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [(line["event"], line["reason"]) for line in lines] == [("oidc_discovery_stale", "status")]


# --- how requests go out ----------------------------------------------------------------------------------


def test_requests_ask_for_an_uncompressed_body_so_the_cap_counts_wire_bytes(idp: FakeIdp) -> None:
    client = make(idp)
    exchange(idp, client)
    run(client.ensure_ready())
    for path in (DISCOVERY, "/jwks", "/token"):
        assert idp.request_headers[path]["accept-encoding"] == "identity", path


def test_proxy_settings_in_the_environment_are_ignored(idp: FakeIdp, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")  # nothing listens there
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    assert run(make(idp).discovery()).token_endpoint == idp.issuer + "/token"


# --- tokens that come back from a refresh --------------------------------------------------------------------


def test_an_id_token_in_a_refresh_answer_is_dropped_unverified(idp: FakeIdp) -> None:
    client = make(idp)
    tokens, _ = exchange(idp, client)
    assert tokens.id_token
    idp.token_overrides = {"id_token": "forged.id.token"}
    renewed = run(client.refresh(tokens.refresh_token or ""))
    assert renewed.id_token is None and renewed.access_token


def test_the_id_token_hint_of_the_logout_url_is_bounded(idp: FakeIdp) -> None:
    client = make(idp)
    at_limit = run(client.end_session_url("h" * 8192))
    assert at_limit is not None and parse_qs(urlsplit(at_limit).query)["id_token_hint"] == ["h" * 8192]
    over = run(client.end_session_url("h" * 8193))
    assert over is not None and "id_token_hint" not in parse_qs(urlsplit(over).query) and len(over) < 400
    assert "id_token_hint" not in parse_qs(urlsplit(run(client.end_session_url("é" * 4097)) or "").query)  # bytes, not characters
    assert "id_token_hint" not in parse_qs(urlsplit(run(client.end_session_url("a\ud800")) or "").query)  # not encodable


# --- keys document --------------------------------------------------------------------------------------


@pytest.mark.parametrize("status, body", [(404, b"{}"), (500, b"{}"), (200, b"nope"), (200, b"[]"), (200, b'{"keys": 5}'), (200, b"{}")])
def test_a_bad_jwks_answer_is_not_ready(idp: FakeIdp, status: int, body: bytes) -> None:
    idp.raw["/jwks"] = (status, body, {})
    client = make(idp)
    assert run(client.ensure_ready()) is False
    assert client.keys_usable() is False


def test_the_jwks_is_capped_at_256_kib(idp: FakeIdp) -> None:
    key = idp.key.jwk()
    idp.raw["/jwks"] = (200, padded_to({"keys": [key]}, oidc.JWKS_CAP_BYTES + 1), {})
    assert run(make(idp).ensure_ready()) is False
    idp.raw["/jwks"] = (200, padded_to({"keys": [key]}, oidc.JWKS_CAP_BYTES), {})
    assert run(make(idp).ensure_ready()) is True


# --- transport ---------------------------------------------------------------------------------------------


def test_a_certificate_from_an_untrusted_ca_is_refused(idp: FakeIdp, tmp_path: Any) -> None:
    client = make(idp, ca_file=other_ca(tmp_path).ca_file)
    with pytest.raises(IdpUnavailable):
        run(client.discovery())
    assert run(client.ensure_ready()) is False
    assert sum(idp.requests.values()) == 0  # the handshake failed, no request was sent


def test_the_default_trust_store_does_not_know_the_test_ca(idp: FakeIdp) -> None:
    with pytest.raises(IdpUnavailable):
        run(make(idp, ca_file=None).discovery())
    assert sum(idp.requests.values()) == 0


def test_a_slow_idp_is_given_up_on(idp: FakeIdp, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oidc, "FETCH_TIMEOUT_SECONDS", 0.3)
    idp.delay = 3.0
    started = time.monotonic()
    with pytest.raises(IdpUnavailable):
        run(make(idp).discovery())
    assert time.monotonic() - started < 2.0


def test_a_trickling_idp_is_cut_off_by_the_total_deadline(idp: FakeIdp, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oidc, "FETCH_TIMEOUT_SECONDS", 0.6)  # every pause (0.25 s) is shorter than this, the whole answer (2.5 s) is not
    idp.drip = 0.25
    started = time.monotonic()
    with pytest.raises(IdpUnavailable):
        run(make(idp).discovery())
    assert time.monotonic() - started < 1.8


def test_a_refused_connection_is_unavailable_not_rejected(idp: FakeIdp) -> None:
    client = make(idp)
    idp.stop()
    for call in (client.discovery(), client.refresh("r")):
        with pytest.raises(IdpUnavailable):
            run(call)


# --- authorization URL ----------------------------------------------------------------------------------------


def test_the_server_sets_its_own_parameters_whatever_the_extras_say(idp: FakeIdp) -> None:
    evil = {k: "evil" for k in ("response_type", "client_id", "redirect_uri", "scope", "state", "nonce", "code_challenge", "code_challenge_method")}
    url = run(make(idp, extra={**evil, "audience": "gateway-control"}).authorization_url(state="st", nonce="nn", challenge="ch"))
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query, keep_blank_values=True).items()}
    assert query == {
        "audience": "gateway-control", "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT,
        "scope": "openid offline_access", "state": "st", "nonce": "nn", "code_challenge": "ch", "code_challenge_method": "S256",
    }
    assert url.count("state=") == 1  # no duplicate parameter for a proxy or the IdP to disagree about


def test_an_authorization_endpoint_that_has_a_query_gets_an_ampersand(idp: FakeIdp) -> None:
    idp.discovery_overrides = {"authorization_endpoint": idp.issuer + "/authorize?tenant=a"}
    url = run(make(idp).authorization_url(state="st", nonce="nn", challenge="ch"))
    parts = urlsplit(url)
    assert parts.path == "/authorize" and parse_qs(parts.query)["tenant"] == ["a"] and parse_qs(parts.query)["state"] == ["st"]


def test_parameter_values_are_percent_encoded(idp: FakeIdp) -> None:
    url = run(make(idp).authorization_url(state="a b&c=d#e", nonce="n+n", challenge="ch"))
    assert "#" not in url and "&c=d" not in url
    query = parse_qs(urlsplit(url).query)
    assert query["state"] == ["a b&c=d#e"] and query["nonce"] == ["n+n"]


# --- the token endpoint ---------------------------------------------------------------------------------------


def exchange(idp: FakeIdp, client: Any = None) -> Any:
    return run(sign_in(client or make(idp), idp))


@pytest.mark.parametrize("status, error", [(400, IdpRejected), (401, IdpRejected), (403, IdpUnavailable), (429, IdpUnavailable), (500, IdpUnavailable), (503, IdpUnavailable), (302, IdpUnavailable)])
def test_token_endpoint_status_maps_to_rejected_or_unavailable(idp: FakeIdp, status: int, error: type[Exception]) -> None:
    client = make(idp)
    url = run(client.authorization_url(state="s", nonce="nn", challenge=pkce_challenge("v" * 64)))
    code = idp.authorize(url)["code"]
    idp.raw["/token"] = (status, b'{"error": "invalid_grant", "error_description": "secret detail"}', {})
    with pytest.raises(error) as caught:
        run(client.exchange_code(code, "v" * 64, "nn"))
    assert "secret detail" not in repr(caught.value) and "invalid_grant" not in repr(caught.value)  # IdP text is never echoed


def test_token_answers_that_are_not_json_objects_are_unavailable(idp: FakeIdp) -> None:
    client = make(idp)
    for body in (b"", b"nope", b"[]", b'"x"', b"\xff"):
        idp.raw["/token"] = (200, body, {})
        with pytest.raises(IdpUnavailable):
            run(client.refresh("r"))


def test_the_token_answer_is_capped_at_128_kib(idp: FakeIdp) -> None:
    client = make(idp)
    idp.raw["/token"] = (200, padded_to({"access_token": "a", "token_type": "Bearer"}, oidc.TOKEN_CAP_BYTES + 1), {})
    with pytest.raises(IdpUnavailable):
        run(client.refresh("r"))
    idp.raw["/token"] = (200, padded_to({"access_token": "a", "token_type": "Bearer"}, oidc.TOKEN_CAP_BYTES), {})
    assert run(client.refresh("r")).access_token == "a"


@pytest.mark.parametrize(
    "overrides",
    [
        {"token_type": "mac"}, {"token_type": None}, {"token_type": 7}, {"token_type": ""},
        {"access_token": None}, {"access_token": ""}, {"access_token": 7}, {"access_token": ["x"]},
        {"access_token": "é" * 4097},  # 8194 bytes: the control plane would refuse it
        {"access_token": "a" * 8193},
        {"access_token": "a\ud800"},  # cannot be written as UTF-8
    ],
)
def test_an_unusable_access_token_is_rejected(idp: FakeIdp, overrides: dict[str, Any]) -> None:
    idp.token_overrides = overrides
    with pytest.raises(IdpRejected):
        exchange(idp)


def test_access_tokens_up_to_8192_bytes_and_any_case_of_bearer_are_accepted(idp: FakeIdp) -> None:
    idp.token_overrides = {"access_token": "a" * 8192, "token_type": "bearer"}
    assert len(exchange(idp)[0].access_token) == 8192
    idp.token_overrides = {"token_type": "BEARER"}
    assert exchange(idp)[0].access_token


@pytest.mark.parametrize(
    "expires_in, lifetime",
    [(120, 120), (1, 1), (86400, 86400), (10**9, 86400), (0, 300), (-5, 300), ("3600", 300), (True, 300), (12.5, 300), (None, 300), ([], 300)],
)
def test_expires_in_is_bounded_and_defaults_to_five_minutes(idp: FakeIdp, clock: Any, expires_in: Any, lifetime: int) -> None:
    idp.token_overrides = {"expires_in": expires_in}
    assert exchange(idp, make(idp, clock=clock))[0].access_expires_at == clock.now + lifetime


def test_the_expiry_follows_the_injected_clock(idp: FakeIdp, clock: Any) -> None:
    client = make(idp, clock=clock)
    first = exchange(idp, client)[0].access_expires_at
    clock.advance(1000)
    assert exchange(idp, client)[0].access_expires_at == first + 1000


def test_a_code_exchange_without_an_id_token_fails(idp: FakeIdp) -> None:
    idp.token_overrides = {"id_token": None}
    with pytest.raises(IdTokenInvalid) as caught:
        exchange(idp)
    assert caught.value.reason == "missing_id_token"
    idp.token_overrides = {"id_token": ""}
    with pytest.raises(IdTokenInvalid):
        exchange(idp)


def test_a_refresh_that_returns_no_refresh_token_keeps_the_old_one(idp: FakeIdp) -> None:
    client = make(idp)
    tokens, _ = exchange(idp, client)
    idp.token_overrides = {"refresh_token": None}
    assert run(client.refresh(tokens.refresh_token or "")).refresh_token == tokens.refresh_token


def test_refresh_sends_the_grant_and_the_client_but_nothing_else(idp: FakeIdp) -> None:
    client = make(idp)
    tokens, _ = exchange(idp, client)
    run(client.refresh(tokens.refresh_token or ""))
    assert idp.token_calls[-1] == {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token, "client_id": CLIENT_ID}


def test_the_code_exchange_sends_pkce_and_the_exact_redirect_uri(idp: FakeIdp) -> None:
    exchange(idp)
    assert idp.token_calls[0] == {
        "grant_type": "authorization_code", "code": idp.token_calls[0]["code"], "redirect_uri": REDIRECT,
        "code_verifier": "v" * 64, "client_id": CLIENT_ID,
    }


def test_the_client_secret_goes_in_a_basic_header_and_survives_special_characters(test_ca: Any, rsa_key: Any) -> None:
    secret = "p@ss:w/rd %+&=é"
    idp = FakeIdp(test_ca, rsa_key, secret=secret)
    try:
        assert exchange(idp, make(idp, secret=secret))[1].subject == "alice"
        assert all("client_secret" not in call and "client_id" not in call for call in idp.token_calls)
        with pytest.raises(IdpRejected):
            exchange(idp, make(idp, secret="p@ss"))  # a prefix of the secret is not the secret
    finally:
        idp.stop()


def test_a_public_client_never_sends_a_secret(idp: FakeIdp) -> None:
    exchange(idp)
    assert all("client_secret" not in call for call in idp.token_calls)


# --- end of session -----------------------------------------------------------------------------------------------


def test_end_session_url_without_a_hint_and_with_a_query_in_the_endpoint(idp: FakeIdp) -> None:
    idp.discovery_overrides = {"end_session_endpoint": idp.issuer + "/logout?tenant=a"}
    url = run(make(idp).end_session_url(None))
    assert url is not None
    query = parse_qs(urlsplit(url).query)
    assert query == {"tenant": ["a"], "post_logout_redirect_uri": ["https://console.example.com/"], "client_id": [CLIENT_ID]}


def test_end_session_url_is_none_when_the_idp_cannot_be_reached(idp: FakeIdp) -> None:
    idp.available = False
    assert run(make(idp).end_session_url("hint")) is None


def test_an_id_token_hint_is_percent_encoded(idp: FakeIdp) -> None:
    url = run(make(idp).end_session_url("a.b&c=d#e"))
    assert url is not None and "#" not in url and "&c=d" not in url
    assert parse_qs(urlsplit(url).query)["id_token_hint"] == ["a.b&c=d#e"]


# --- the log ----------------------------------------------------------------------------------------------------------


def test_a_failed_fetch_logs_a_fixed_reason_and_no_address(idp: FakeIdp, capsys: pytest.CaptureFixture[str]) -> None:
    idp.available = False
    assert run(make(idp).ensure_ready()) is False
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [(line["event"], line["level"], line["reason"]) for line in lines] == [("oidc_fetch_failed", "warn", "status")]
    assert "127.0.0.1" not in json.dumps(lines)


def test_a_discovery_for_another_issuer_logs_only_the_reason(idp: FakeIdp, capsys: pytest.CaptureFixture[str]) -> None:
    idp.discovery_overrides = {"issuer": "https://evil.example.com/secret-path"}
    run(make(idp).ensure_ready())
    err = capsys.readouterr().err
    assert "issuer_mismatch" in err and "evil.example.com" not in err and "secret-path" not in err


# --- a transport failure never puts its own text anywhere --------------------------------------------------------------


def _port(idp: FakeIdp) -> str:
    return idp.issuer.rsplit(":", 1)[1]


def _closed_port() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return str(probe.getsockname()[1])  # nobody listens once the probe is closed


def _unreachable(idp: FakeIdp, kind: str, tmp_path: Any) -> OidcClient:
    """An IdP nobody listens on (`refused`) or one whose certificate the console does not trust (`tls`)."""
    if kind == "refused":
        client = make(idp)
        idp.stop()
        return client
    return make(idp, ca_file=other_ca(tmp_path).ca_file)


@pytest.mark.parametrize("kind", ["refused", "tls"])
def test_an_unreachable_idp_logs_exactly_the_reason_unreachable(idp: FakeIdp, kind: str, tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    port = _port(idp)
    assert run(_unreachable(idp, kind, tmp_path).ensure_ready()) is False
    err = capsys.readouterr().err
    lines = [json.loads(line) for line in err.splitlines()]
    assert [(line["event"], line["level"], line["reason"]) for line in lines] == [("oidc_fetch_failed", "warn", "unreachable")]
    for text in ("127.0.0.1", port, "Errno", "CERTIFICATE", "certificate", "refused", "Connect", "SSL", "Traceback"):
        assert text not in err


@pytest.mark.parametrize("kind", ["refused", "tls"])
def test_an_unreachable_idp_raises_the_fixed_reason_from_every_call(idp: FakeIdp, kind: str, tmp_path: Any) -> None:
    port = _port(idp)
    client = _unreachable(idp, kind, tmp_path)
    calls = (client.discovery(), client.exchange_code("code", VERIFIER, "nn"), client.refresh("r"))
    for call in calls:
        with pytest.raises(IdpUnavailable) as raised:
            run(call)
        assert str(raised.value) == "unreachable" and raised.value.args == ("unreachable",)
        assert repr(raised.value) == "IdpUnavailable('unreachable')"
        assert port not in str(raised.value) and "127.0.0.1" not in repr(raised.value)


def test_a_refetch_that_finds_the_idp_gone_logs_the_fixed_reason_for_the_stale_document(idp: FakeIdp, capsys: pytest.CaptureFixture[str]) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    run(client.discovery())
    idp.stop()
    ticker.advance(oidc.DISCOVERY_REFRESH_SECONDS + 1)
    run(client.discovery())  # served from the old document
    err = capsys.readouterr().err
    assert [json.loads(line)["reason"] for line in err.splitlines()] == ["unreachable"]
    assert "127.0.0.1" not in err and "Errno" not in err


@pytest.mark.parametrize("kind", ["refused", "tls"])
def test_a_jwks_that_cannot_be_fetched_logs_the_fixed_reason_and_not_the_cause(
    idp: FakeIdp, kind: str, tmp_path: Any, rsa_key: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Discovery works, only the key set is out of reach: the fetch error carries the transport error as its cause."""
    other = FakeIdp(other_ca(tmp_path), rsa_key)  # a server whose certificate the console does not trust
    try:
        dead = _port(other) if kind == "tls" else _closed_port()
        idp.discovery_overrides = {"jwks_uri": f"https://127.0.0.1:{dead}/jwks"}
        client = make(idp)
        assert run(client.ensure_ready()) is False
        with pytest.raises(IdpUnavailable) as raised:
            run(client._refresh_keys())  # noqa: SLF001 - the one place the key fetch can be hit with no cool-down in the way
        assert str(raised.value) == "unreachable"
    finally:
        other.stop()
    err = capsys.readouterr().err
    assert [(json.loads(line)["event"], json.loads(line)["reason"]) for line in err.splitlines()] == [("oidc_fetch_failed", "unreachable")]
    for text in ("127.0.0.1", dead, "Errno", "CERTIFICATE", "certificate", "refused", "Connect", "SSL", "Traceback"):
        assert text not in err
