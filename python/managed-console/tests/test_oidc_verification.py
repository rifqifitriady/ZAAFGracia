"""ID token verification, key handling and the pure helpers of the OIDC client (spec §5.2, §18)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fake_idp import CLIENT_ID, FakeIdp, SigningKey, _uint, b64url, sign_token
from oidc_support import hand_clocked, hmac_token, id_claims, make, run, sign_in

from zaaf_console_managed.oidc import IdpUnavailable, IdTokenInvalid, clean_display, parse_jwks, pkce_challenge


def refused(idp: FakeIdp, token: str, nonce: str = "nn", client: Any = None) -> str:
    with pytest.raises(IdTokenInvalid) as caught:
        run((client or make(idp)).verify_id_token(token, nonce))
    assert len(token) < 20 or token not in str(caught.value)  # the reason names a check, never the token
    return caught.value.reason


def signed(idp: FakeIdp, claims: dict[str, Any] | None = None, **header: Any) -> str:
    base = {"alg": idp.key.alg, "kid": idp.key.kid, "typ": "JWT", **header}
    return sign_token({k: v for k, v in base.items() if v is not None}, claims if claims is not None else id_claims(idp), idp.key)


# --- helpers --------------------------------------------------------------------------------------


def test_pkce_challenge_matches_the_rfc_7636_vector() -> None:
    assert pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("plain text", "plain text"),
        ("", ""),
        ("Zoë 田中 😀", "Zoë 田中 😀"),
        ("a\nb\tc\rd", "a�b�c�d"),
        ("a\x7fb", "a�b"),
        ("a\x85b\x9bc", "a�b�c"),  # C1 controls (NEL, CSI)
        ("a‪b‫c‬d‮e", "a�b�c�d�e"),  # bidi embeddings and overrides
        ("a⁦b⁧c⁨d⁩e", "a�b�c�d�e"),  # bidi isolates
        ("a\u200eb\u200fc\u061cd", "a\ufffdb\ufffdc\ufffdd"),  # directional marks
        ("a\u2028b\u2029c", "a\ufffdb\ufffdc"),  # line and paragraph separators
        ("\ufeffa", "\ufffda"),  # byte order mark
        ("a\ud800b\udfffc", "a\ufffdb\ufffdc"),  # lone surrogates cannot be written as UTF-8
    ],
)
def test_clean_display_replaces_control_and_bidi_characters(text: str, expected: str) -> None:
    assert clean_display(text) == expected


def test_clean_display_cuts_at_128_characters() -> None:
    assert clean_display("x" * 128) == "x" * 128
    assert clean_display("x" * 129) == "x" * 128
    assert clean_display("‮" * 200) == "�" * 128


def test_clean_display_always_encodes_as_utf8() -> None:
    hostile = "".join(chr(c) for c in (0xD800, 0xDBFF, 0xDC00, 0xDFFF, 0x41, 0xFFFE, 0x10FFFF))
    assert clean_display(hostile).encode("utf-8")


# --- what the display and auth_time are made of -----------------------------------------------------


def test_display_prefers_username_then_email_and_ignores_non_strings(idp: FakeIdp) -> None:
    client = make(idp)
    assert run(sign_in(client, idp, preferred_username="", email="e@example.com"))[1].display == "e@example.com"
    assert run(sign_in(client, idp, preferred_username=5, email=["x"]))[1].display == "alice"
    assert run(sign_in(client, idp, preferred_username="Alice", email="e@example.com"))[1].display == "Alice"


@pytest.mark.parametrize("auth_time", [True, 12.5, "1234", [1], None])
def test_auth_time_that_is_not_an_integer_is_dropped(idp: FakeIdp, auth_time: Any) -> None:
    idp.id_overrides = {"auth_time": auth_time}
    assert run(sign_in(make(idp), idp))[1].auth_time is None


# --- claims -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"aud": None}, "MissingRequiredClaimError"),
        ({"iss": None}, "MissingRequiredClaimError"),
        ({"exp": None}, "MissingRequiredClaimError"),
        ({"aud": []}, "MissingRequiredClaimError"),
        ({"aud": ["other", "another"]}, "InvalidAudienceError"),
        ({"aud": ["other", "another"], "azp": CLIENT_ID}, "InvalidAudienceError"),
        ({"aud": [CLIENT_ID, "other"], "azp": "other"}, "azp_mismatch"),
        ({"aud": [CLIENT_ID, "other"], "azp": None}, "azp_mismatch"),
        ({"azp": "other-client"}, "azp_mismatch"),  # one audience, but another party was authorized
        ({"azp": ""}, "azp_mismatch"),
        ({"azp": 7}, "azp_mismatch"),
        ({"azp": [CLIENT_ID]}, "azp_mismatch"),
        ({"sub": "a\ud800"}, "missing_claim"),  # cannot be written as UTF-8
        ({"iss": "https://evil.example.com"}, "InvalidIssuerError"),
        ({"nonce": 7}, "nonce_mismatch"),
        ({"nonce": ""}, "nonce_mismatch"),
        ({"nonce": "NN"}, "nonce_mismatch"),
        ({"nonce": "nn "}, "nonce_mismatch"),
        ({"sub": ""}, "missing_claim"),
        ({"sub": "s" * 256}, "missing_claim"),
        ({"sub": 123}, "InvalidSubjectError"),
        ({"nbf": int(time.time()) + 3600}, "ImmatureSignatureError"),
    ],
)
def test_claim_checks_each_refuse_their_own_violation(idp: FakeIdp, changes: dict[str, Any], reason: str) -> None:
    assert refused(idp, signed(idp, id_claims(idp, **changes))) == reason


def test_the_untampered_token_and_the_limits_of_sub_and_azp_are_accepted(idp: FakeIdp) -> None:
    client = make(idp)
    assert run(client.verify_id_token(signed(idp), "nn")).subject == "alice"
    assert run(client.verify_id_token(signed(idp, id_claims(idp, sub="s" * 255)), "nn")).subject == "s" * 255
    two = id_claims(idp, aud=[CLIENT_ID, "other"], azp=CLIENT_ID)
    assert run(client.verify_id_token(signed(idp, two), "nn")).subject == "alice"
    one = id_claims(idp, azp=CLIENT_ID)
    assert run(client.verify_id_token(signed(idp, one), "nn")).subject == "alice"


def test_the_expected_nonce_is_what_the_caller_holds_not_what_the_token_says(idp: FakeIdp) -> None:
    assert refused(idp, signed(idp), nonce="something-else") == "nonce_mismatch"


def test_an_empty_expected_nonce_fails_closed(idp: FakeIdp) -> None:
    assert refused(idp, signed(idp, id_claims(idp, nonce="")), nonce="") == "nonce_mismatch"
    assert refused(idp, signed(idp), nonce="") == "nonce_mismatch"
    assert refused(idp, signed(idp, id_claims(idp, nonce=None)), nonce="") == "nonce_mismatch"


@pytest.mark.parametrize("claim", ["a\ud800", "\udfff", "é\ud83d"])
def test_a_nonce_that_is_not_valid_unicode_is_an_invalid_token_not_a_crash(idp: FakeIdp, claim: str) -> None:
    assert refused(idp, signed(idp, id_claims(idp, nonce=claim))) == "nonce_mismatch"
    assert refused(idp, signed(idp), nonce=claim) == "nonce_mismatch"


@pytest.mark.parametrize(
    "claim, offset, accepted",
    [
        ("exp", -20, True),  # inside the 30 s skew
        ("exp", -40, False),
        ("iat", 20, True),
        ("iat", 40, False),
        ("nbf", 20, True),
        ("nbf", 40, False),
    ],
)
def test_clock_skew_is_thirty_seconds(idp: FakeIdp, claim: str, offset: int, accepted: bool) -> None:
    token = signed(idp, id_claims(idp, **{claim: int(time.time()) + offset}))
    if accepted:
        assert run(make(idp).verify_id_token(token, "nn")).subject == "alice"
    else:
        assert refused(idp, token) in ("ExpiredSignatureError", "ImmatureSignatureError")


# --- signature and algorithm --------------------------------------------------------------------------


def test_a_payload_changed_after_signing_is_refused(idp: FakeIdp) -> None:
    header, _, signature = signed(idp).split(".")
    payload = b64url(json.dumps(id_claims(idp, sub="mallory")).encode())
    assert refused(idp, f"{header}.{payload}.{signature}") == "InvalidSignatureError"


def test_a_damaged_signature_is_refused(idp: FakeIdp) -> None:
    header, payload, signature = signed(idp).split(".")
    flipped = ("A" if signature[0] != "A" else "B") + signature[1:]
    assert refused(idp, f"{header}.{payload}.{flipped}") == "InvalidSignatureError"
    assert refused(idp, f"{header}.{payload}.") in ("InvalidSignatureError", "malformed", "DecodeError")


@pytest.mark.parametrize("token", ["", "a", "a.b", "a.b.c", "....", "é.é.é", "a\ud800.b.c", "eyJhbGciOiJSUzI1NiJ9.e30.", "x" * 5000])
def test_malformed_tokens_are_refused(idp: FakeIdp, token: str) -> None:
    refused(idp, token)


def test_hs256_signed_with_the_public_key_is_refused(idp: FakeIdp) -> None:
    public_pem = idp.key.private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    for secret in (public_pem, public_pem.strip(), idp.key.jwk()["n"].encode()):
        assert refused(idp, hmac_token(id_claims(idp), secret)) == "alg_not_allowed"


def test_a_token_that_carries_its_own_key_is_not_trusted(idp: FakeIdp) -> None:
    attacker = SigningKey("rsa-1", "RS256")
    token = sign_token(
        {"alg": "RS256", "kid": "rsa-1", "jwk": attacker.jwk(), "jku": idp.issuer + "/jwks", "x5c": ["AAAA"]},
        id_claims(idp, sub="mallory"), attacker,
    )
    assert refused(idp, token) == "InvalidSignatureError"


def test_an_algorithm_outside_the_configured_list_is_refused(idp: FakeIdp) -> None:
    assert run(sign_in(make(idp, algorithms=("RS256",)), idp))[1].subject == "alice"
    assert refused(idp, signed(idp), client=make(idp, algorithms=("ES256",))) == "alg_not_allowed"


def test_an_es256_idp_signs_in_and_a_key_is_only_good_for_its_own_algorithm(test_ca: Any) -> None:
    ec_key = SigningKey("ec-1", "ES256")
    idp = FakeIdp(test_ca, ec_key)
    try:
        client = make(idp)
        assert run(sign_in(client, idp))[1].subject == "alice"
        # an ES256 signature under the kid of the RSA key (alg confusion) is not matched to any key
        rsa_kid_token = sign_token({"alg": "ES256", "kid": "rsa-1"}, id_claims(idp), ec_key)
        assert refused(idp, rsa_kid_token, client=client) == "unknown_kid"
        # a token that names RS256 for the EC key's kid is not matched either
        assert refused(idp, sign_token({"alg": "RS256", "kid": "ec-1"}, id_claims(idp), ec_key), client=client) == "unknown_kid"
    finally:
        idp.stop()


# --- keys: rotation, the fetch limit, staleness -----------------------------------------------------------


def test_a_rotated_key_is_picked_up_once_the_fetch_limit_allows(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    run(sign_in(client, idp))
    idp.key = SigningKey("rsa-2", "RS256")
    ticker.advance(31)
    assert run(sign_in(client, idp))[1].subject == "alice"
    assert idp.requests["/jwks"] == 2


def test_unknown_kids_cannot_make_the_server_fetch_keys_more_than_once_per_thirty_seconds(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    idp.id_header = {"kid": "ghost"}
    for _ in range(5):
        with pytest.raises(IdTokenInvalid) as caught:
            run(sign_in(client, idp))
        assert caught.value.reason == "unknown_kid"
    assert idp.requests["/jwks"] == 1
    ticker.advance(29)
    with pytest.raises(IdTokenInvalid):
        run(sign_in(client, idp))
    assert idp.requests["/jwks"] == 1
    ticker.advance(2)
    with pytest.raises(IdTokenInvalid):
        run(sign_in(client, idp))
    assert idp.requests["/jwks"] == 2


def test_a_new_kid_inside_the_limit_is_refused_until_the_limit_passes(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    run(sign_in(client, idp))
    idp.key = SigningKey("rsa-2", "RS256")
    with pytest.raises(IdTokenInvalid) as caught:
        run(sign_in(client, idp))
    assert caught.value.reason == "unknown_kid" and idp.requests["/jwks"] == 1
    ticker.advance(30)
    assert run(sign_in(client, idp))[1].subject == "alice"


def test_concurrent_sign_ins_after_a_rotation_share_one_key_fetch(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    run(sign_in(client, idp))
    idp.key = SigningKey("rsa-2", "RS256")
    ticker.advance(31)
    idp.delay = 0.1
    tokens = [signed(idp, id_claims(idp, sub=f"user-{n}")) for n in range(6)]

    async def verify_all() -> list[str]:
        return [identity.subject for identity in await asyncio.gather(*(client.verify_id_token(t, "nn") for t in tokens))]

    assert run(verify_all()) == [f"user-{n}" for n in range(6)]
    assert idp.requests["/jwks"] == 2


def test_keys_are_refreshed_after_five_minutes_and_usable_for_fifteen_without_the_idp(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    assert client.keys_usable() is False  # nothing fetched yet
    assert run(client.ensure_ready()) is True
    assert idp.requests["/jwks"] == 1
    ticker.advance(299)
    run(client.ensure_ready())
    assert idp.requests["/jwks"] == 1
    ticker.advance(2)
    run(client.ensure_ready())
    assert idp.requests["/jwks"] == 2
    idp.available = False
    token = signed(idp)
    ticker.advance(31)
    assert run(client.verify_id_token(token, "nn")).subject == "alice"  # stale keys still verify, within 15 minutes
    ticker.advance(800)  # 832 s since the last good fetch
    assert client.keys_usable() is True
    ticker.advance(100)  # 932 s
    assert client.keys_usable() is False
    with pytest.raises(IdpUnavailable):
        run(client.verify_id_token(token, "nn"))
    idp.available = True
    assert run(client.ensure_ready()) is False  # the failed attempt above is inside the 30 s limit
    ticker.advance(31)
    assert run(client.ensure_ready()) is True


def test_a_jwks_without_a_usable_key_never_replaces_the_good_keys(idp: FakeIdp) -> None:
    client = make(idp)
    ticker = hand_clocked(client)
    token = signed(idp)
    assert run(client.ensure_ready()) is True
    for bad in ([], [{"kty": "oct", "k": "AAAA", "kid": "rsa-1"}]):
        idp.jwks_keys = bad
        ticker.advance(301)
        run(client.ensure_ready())
        assert run(client.verify_id_token(token, "nn")).subject == "alice"
    assert idp.requests["/jwks"] == 3


def test_a_first_jwks_without_a_usable_key_is_not_ready(idp: FakeIdp) -> None:
    idp.jwks_keys = []
    client = make(idp)
    assert run(client.ensure_ready()) is False
    assert client.keys_usable() is False


# --- the JWKS parser --------------------------------------------------------------------------------------


def _jwk(**changes: Any) -> dict[str, Any]:
    key = SigningKey("k1", "RS256").jwk()
    return {k: v for k, v in {**key, **changes}.items() if v is not None}


def test_parse_jwks_keeps_usable_rsa_and_ec_keys() -> None:
    rsa_jwk, ec_jwk = _jwk(kid="r"), SigningKey("e", "ES256").jwk()
    keys = parse_jwks({"keys": [rsa_jwk, ec_jwk, _jwk(kid="no-alg", alg=None, use=None)]})
    assert set(keys) == {("r", "RS256"), ("e", "ES256"), ("no-alg", "RS256")}


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param({"d": "AQAB"}, id="rsa private exponent"),
        pytest.param({"p": "AQAB"}, id="rsa prime"),
        pytest.param({"oth": []}, id="rsa other primes"),
        pytest.param({"use": "enc"}, id="encryption key"),
        pytest.param({"kid": None}, id="no kid"),
        pytest.param({"kid": ""}, id="empty kid"),
        pytest.param({"kid": 7}, id="numeric kid"),
        pytest.param({"alg": "RS512"}, id="other algorithm"),
        pytest.param({"alg": "HS256"}, id="hmac algorithm"),
        pytest.param({"kty": "oct", "k": "AAAA"}, id="symmetric key"),
        pytest.param({"e": _uint(3)}, id="small exponent"),
        pytest.param({"e": _uint(65536)}, id="even exponent"),
        pytest.param({"e": "***"}, id="exponent not base64url"),
        pytest.param({"n": None}, id="no modulus"),
        pytest.param({"n": _uint((1 << 2046) | 1)}, id="2047-bit modulus"),
        pytest.param({"n": _uint((1 << 8192) | 1)}, id="8193-bit modulus"),
        pytest.param({"n": "not base64url!"}, id="modulus not base64url"),
    ],
)
def test_parse_jwks_skips_what_it_must_not_use(entry: dict[str, Any]) -> None:
    assert parse_jwks({"keys": [_jwk(**entry)]}) == {}


def test_parse_jwks_modulus_size_limits_are_inclusive() -> None:
    low = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_numbers()
    assert low.n.bit_length() == 2048
    assert ("k1", "RS256") in parse_jwks({"keys": [_jwk(n=_uint(low.n))]})
    # 4096-bit key: well inside the range
    big = rsa.generate_private_key(public_exponent=65537, key_size=4096).public_key().public_numbers()
    assert ("k1", "RS256") in parse_jwks({"keys": [_jwk(n=_uint(big.n))]})


def test_parse_jwks_ec_keys_must_be_p256_public_keys() -> None:
    good = SigningKey("e", "ES256").jwk()
    assert ("e", "ES256") in parse_jwks({"keys": [good]})
    assert parse_jwks({"keys": [{**good, "crv": "P-384"}]}) == {}
    assert parse_jwks({"keys": [{**good, "d": "AQAB"}]}) == {}
    assert parse_jwks({"keys": [{**good, "x": "AAAA", "y": "AAAA"}]}) == {}  # not on the curve
    assert parse_jwks({"keys": [{**good, "alg": "ES384"}]}) == {}


def test_parse_jwks_tolerates_junk_entries_and_rejects_a_bad_document() -> None:
    assert parse_jwks({"keys": ["x", 3, None, [], {}]}) == {}
    for document in ({}, {"keys": None}, {"keys": {}}, {"keys": "x"}):
        with pytest.raises(IdpUnavailable):
            parse_jwks(document)
