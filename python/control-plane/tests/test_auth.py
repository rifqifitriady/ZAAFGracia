"""Token checks (spec §3) against the fake issuer, without the HTTP app."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

import pytest
from conftest import FakeClock, oidc_settings
from oidc_issuer import DISCOVERY_PATH, JWKS_PATH, REDIRECT_PATH, FakeIssuer, SigningKey, b64url, sign_token

from gateway_control.auth import (
    AuthenticationRequired,
    IdpUnavailable,
    KeyCache,
    Principal,
    TokenRejected,
    TokenVerifier,
    parse_jwks,
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def make_verifier(issuer: FakeIssuer, clock: FakeClock, **overrides: Any) -> tuple[TokenVerifier, KeyCache]:
    oidc = oidc_settings(issuer, **overrides)
    keys = KeyCache(oidc, clock=clock)
    return TokenVerifier(oidc, keys), keys


def verify(verifier: TokenVerifier, token: str) -> Principal:
    return run(verifier.verify(f"Bearer {token}"))


def reason(verifier: TokenVerifier, token: str) -> str:
    with pytest.raises(TokenRejected) as rejected:
        verify(verifier, token)
    return rejected.value.reason


@pytest.fixture
def verifier(issuer: FakeIssuer, clock: FakeClock) -> TokenVerifier:
    verifier, keys = make_verifier(issuer, clock)
    assert run(keys.refresh())
    return verifier


def test_valid_rs256_and_es256_tokens(verifier: TokenVerifier, issuer: FakeIssuer, rsa_key: SigningKey, ec_key: SigningKey) -> None:
    for key in (rsa_key, ec_key):
        principal = verify(verifier, issuer.token(key, "alice", groups=["gc-admins"]))
        assert (principal.issuer, principal.subject) == (issuer.issuer, "alice")
        assert principal.claims["groups"] == ["gc-admins"]


def test_the_scheme_is_case_insensitive(verifier: TokenVerifier, issuer: FakeIssuer, rsa_key: SigningKey) -> None:
    assert run(verifier.verify("bearer " + issuer.token(rsa_key))).subject == "alice"


def test_audience_may_be_an_array(verifier: TokenVerifier, issuer: FakeIssuer, rsa_key: SigningKey) -> None:
    assert verify(verifier, issuer.token(rsa_key, aud=["other", "gateway-control"])).subject == "alice"


def test_a_missing_header_needs_authentication(verifier: TokenVerifier) -> None:
    for header in (None, "", "   "):
        with pytest.raises(AuthenticationRequired):
            run(verifier.verify(header))


@pytest.mark.parametrize("header", ["Basic YWxpY2U6cHc=", "Bearer", "Bearer a b", "Token abc"])
def test_other_authorization_values_are_malformed(verifier: TokenVerifier, header: str) -> None:
    with pytest.raises(TokenRejected) as rejected:
        run(verifier.verify(header))
    assert rejected.value.reason == "malformed"


def test_expiry_is_checked_with_30_seconds_of_skew(verifier: TokenVerifier, issuer: FakeIssuer, rsa_key: SigningKey) -> None:
    now = int(time.time())
    assert verify(verifier, issuer.token(rsa_key, exp=now - 20)).subject == "alice"
    assert reason(verifier, issuer.token(rsa_key, exp=now - 40)) == "expired"


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        ({"iss": "https://other.example"}, "issuer_mismatch"),
        ({"aud": "other"}, "audience_mismatch"),
        ({"aud": ["a", "b"]}, "audience_mismatch"),
        ({"nbf": "future"}, "not_yet_valid"),
        ({"iat": "future"}, "not_yet_valid"),
        ({"sub": None}, "missing_claim"),
        ({"sub": ""}, "missing_claim"),
        ({"sub": "x" * 256}, "missing_claim"),
        ({"exp": None}, "missing_claim"),
        ({"aud": None}, "missing_claim"),
    ],
)
def test_claim_failures(verifier: TokenVerifier, issuer: FakeIssuer, rsa_key: SigningKey, claims: dict[str, Any], expected: str) -> None:
    now = int(time.time())
    claims = {k: (now + 120 if v == "future" else v) for k, v in claims.items()}
    sub = claims.pop("sub", "alice")
    assert reason(verifier, issuer.token(rsa_key, sub, **claims)) == expected


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ({"alg": "none"}, "alg_not_allowed"),
        ({"alg": "HS256"}, "alg_not_allowed"),
        ({"alg": "RS512"}, "alg_not_allowed"),
        ({"kid": None}, "malformed"),
        ({"typ": "JOSE"}, "malformed"),
        ({"crit": ["exp"]}, "malformed"),
    ],
)
def test_header_failures(verifier: TokenVerifier, issuer: FakeIssuer, rsa_key: SigningKey, header: dict[str, Any], expected: str) -> None:
    assert reason(verifier, issuer.token(rsa_key, header=header)) == expected


def test_hs256_signed_with_the_rsa_public_key_is_refused(verifier: TokenVerifier, issuer: FakeIssuer, rsa_key: SigningKey) -> None:
    now = int(time.time())
    claims = {"iss": issuer.issuer, "aud": "gateway-control", "sub": "mallory", "exp": now + 300}
    token = sign_token({"alg": "HS256", "typ": "JWT", "kid": rsa_key.kid}, claims, rsa_key)
    assert reason(verifier, token) == "alg_not_allowed"


def test_at_jwt_type_is_accepted(verifier: TokenVerifier, issuer: FakeIssuer, rsa_key: SigningKey) -> None:
    assert verify(verifier, issuer.token(rsa_key, header={"typ": "at+jwt"})).subject == "alice"


def test_a_forged_signature_is_refused(verifier: TokenVerifier, issuer: FakeIssuer) -> None:
    impostor = SigningKey("rsa-1", "RS256")  # same kid, different key
    assert reason(verifier, issuer.token(impostor)) == "bad_signature"


def test_garbage_and_oversize_tokens(verifier: TokenVerifier) -> None:
    assert reason(verifier, "not-a-jwt") == "malformed"
    assert reason(verifier, "a" * 8193) == "too_large"


def test_an_algorithm_not_configured_is_refused(issuer: FakeIssuer, clock: FakeClock, ec_key: SigningKey) -> None:
    verifier, keys = make_verifier(issuer, clock, algorithms=("RS256",))
    run(keys.refresh())
    assert reason(verifier, issuer.token(ec_key)) == "alg_not_allowed"


def test_jku_and_x5u_headers_are_never_fetched(verifier: TokenVerifier, issuer: FakeIssuer, rsa_key: SigningKey) -> None:
    header = {"jku": issuer.issuer + "/attacker-jwks", "x5u": issuer.issuer + "/attacker-cert"}
    assert verify(verifier, issuer.token(rsa_key, header=header)).subject == "alice"
    assert issuer.fetches["/attacker-jwks"] == 0 and issuer.fetches["/attacker-cert"] == 0


def test_an_unknown_kid_refreshes_once_then_is_rejected(issuer: FakeIssuer, clock: FakeClock) -> None:
    verifier, keys = make_verifier(issuer, clock)
    assert run(keys.refresh())
    assert issuer.jwks_fetches == 1
    clock.advance(31)
    assert reason(verifier, issuer.token(SigningKey("rotated-1"))) == "unknown_kid"
    assert issuer.jwks_fetches == 2
    assert reason(verifier, issuer.token(SigningKey("rotated-2"))) == "unknown_kid"
    assert issuer.jwks_fetches == 2  # a second unknown kid within 30 s causes no fetch


def test_a_rotated_key_is_picked_up_by_that_refresh(issuer: FakeIssuer, clock: FakeClock, rsa_key: SigningKey) -> None:
    verifier, keys = make_verifier(issuer, clock)
    run(keys.refresh())
    rotated = SigningKey("rsa-2")
    issuer.keys = [rsa_key, rotated]
    clock.advance(31)
    assert verify(verifier, issuer.token(rotated)).subject == "alice"


def test_concurrent_unknown_kids_share_one_refresh(issuer: FakeIssuer, clock: FakeClock) -> None:
    verifier, keys = make_verifier(issuer, clock)
    run(keys.refresh())
    clock.advance(31)
    tokens = [issuer.token(SigningKey(f"unknown-{i}")) for i in range(5)]

    async def all_at_once() -> list[BaseException | Principal]:
        return await asyncio.gather(*(verifier.verify(f"Bearer {t}") for t in tokens), return_exceptions=True)

    results = run(all_at_once())
    assert all(isinstance(r, TokenRejected) and r.reason == "unknown_kid" for r in results)
    assert issuer.jwks_fetches == 2


def test_keys_are_refreshed_after_300_seconds(verifier: TokenVerifier, issuer: FakeIssuer, clock: FakeClock, rsa_key: SigningKey) -> None:
    clock.advance(299)
    verify(verifier, issuer.token(rsa_key))
    assert issuer.jwks_fetches == 1
    clock.advance(2)
    verify(verifier, issuer.token(rsa_key))
    assert issuer.jwks_fetches == 2


def test_discovery_is_read_again_after_an_hour(verifier: TokenVerifier, issuer: FakeIssuer, clock: FakeClock, rsa_key: SigningKey) -> None:
    assert issuer.fetches[DISCOVERY_PATH] == 1
    clock.advance(301)
    verify(verifier, issuer.token(rsa_key))
    assert (issuer.fetches[DISCOVERY_PATH], issuer.jwks_fetches) == (1, 2)
    clock.advance(3300)
    verify(verifier, issuer.token(rsa_key))
    assert (issuer.fetches[DISCOVERY_PATH], issuer.jwks_fetches) == (2, 3)


def test_keys_older_than_900_seconds_make_the_idp_unavailable(issuer: FakeIssuer, clock: FakeClock, rsa_key: SigningKey) -> None:
    verifier, keys = make_verifier(issuer, clock)
    run(keys.refresh())
    issuer.available = False
    clock.advance(600)
    assert verify(verifier, issuer.token(rsa_key)).subject == "alice"  # refresh failed; keys still usable
    clock.advance(301)
    with pytest.raises(IdpUnavailable):
        verify(verifier, issuer.token(rsa_key))
    issuer.available = True
    clock.advance(30)
    assert verify(verifier, issuer.token(rsa_key)).subject == "alice"


def test_an_idp_outage_at_start_is_not_fatal(issuer: FakeIssuer, clock: FakeClock, rsa_key: SigningKey) -> None:
    verifier, keys = make_verifier(issuer, clock)
    issuer.available = False
    assert run(keys.refresh()) is False
    assert run(keys.ensure_ready()) is False
    issuer.available = True
    assert run(keys.ensure_ready()) is False  # at most one fetch per 30 s
    clock.advance(30)
    assert run(keys.ensure_ready()) is True
    assert verify(verifier, issuer.token(rsa_key)).subject == "alice"


def test_discovery_with_a_mismatched_issuer_is_rejected(issuer: FakeIssuer, clock: FakeClock, capsys: pytest.CaptureFixture[str]) -> None:
    issuer.discovery = {"issuer": "https://attacker.example"}
    _, keys = make_verifier(issuer, clock)
    assert run(keys.refresh()) is False
    assert keys.usable() is False
    assert issuer.jwks_fetches == 0
    assert '"event":"oidc_discovery_invalid"' in capsys.readouterr().err


def test_discovery_must_point_to_an_https_jwks(issuer: FakeIssuer, clock: FakeClock) -> None:
    issuer.discovery = {"jwks_uri": issuer.issuer.replace("https://", "http://") + JWKS_PATH}
    _, keys = make_verifier(issuer, clock)
    assert run(keys.refresh()) is False


def test_oversize_discovery_is_rejected(issuer: FakeIssuer, clock: FakeClock, capsys: pytest.CaptureFixture[str]) -> None:
    issuer.discovery = {"padding": "x" * (64 * 1024)}
    _, keys = make_verifier(issuer, clock)
    assert run(keys.refresh()) is False
    assert '"reason":"too_large"' in capsys.readouterr().err


def test_redirects_are_not_followed(issuer: FakeIssuer, clock: FakeClock) -> None:
    _, keys = make_verifier(issuer, clock, discovery_url=issuer.issuer + REDIRECT_PATH)
    assert run(keys.refresh()) is False
    assert issuer.fetches[DISCOVERY_PATH] == 0


def test_the_idp_certificate_is_verified(issuer: FakeIssuer, clock: FakeClock) -> None:
    _, keys = make_verifier(issuer, clock, ca_file=None)  # system trust store: the test CA is unknown
    assert run(keys.refresh()) is False
    assert sum(issuer.fetches.values()) == 0  # the handshake failed before any request


def test_parse_jwks_keeps_only_usable_signing_keys(rsa_key: SigningKey, ec_key: SigningKey) -> None:
    weak = SigningKey("weak", "RS256", rsa_bits=1024)
    encryption = {**rsa_key.jwk(), "kid": "enc", "use": "enc"}
    wrong_alg = {**rsa_key.jwk(), "kid": "ps", "alg": "PS256"}
    other_curve = {**ec_key.jwk(), "kid": "p384", "crv": "P-384"}
    private = {**rsa_key.jwk(), "kid": "private", "d": "AQAB"}
    keys = parse_jwks({"keys": [rsa_key.jwk(), ec_key.jwk(), weak.jwk(), encryption, wrong_alg, other_curve, private, "junk", {"kty": "RSA"}]})
    assert set(keys) == {("rsa-1", "RS256"), ("ec-1", "ES256")}


# --- JWKS entries V4 would refuse (I1) -----------------------------------------------------------


def _odd_modulus(bits: int) -> int:
    """An odd integer of exactly `bits` bits. Not a real RSA modulus: only its size matters here."""
    return (1 << (bits - 1)) | (1 << (bits // 2)) | 1


def _rsa_jwk(kid: str, *, n: int, e: int = 65537, **extra: Any) -> dict[str, Any]:
    def uint(value: int) -> str:
        return b64url(value.to_bytes((value.bit_length() + 7) // 8, "big"))

    return {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid, "n": uint(n), "e": uint(e), **extra}


def _skipped(document: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> tuple[set[str], list[dict[str, Any]]]:
    capsys.readouterr()
    keys = parse_jwks(document)
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    return {kid for kid, _ in keys}, [e for e in events if e["event"] == "oidc_jwk_skipped"]


def test_parse_jwks_accepts_the_size_and_exponent_limits(capsys: pytest.CaptureFixture[str]) -> None:
    entries = [
        _rsa_jwk("min", n=_odd_modulus(2048)),
        _rsa_jwk("max", n=_odd_modulus(8192)),
        _rsa_jwk("e-low", n=_odd_modulus(2048), e=65537),
        _rsa_jwk("e-high", n=_odd_modulus(2048), e=2**64 - 1),
    ]
    kids, skipped = _skipped({"keys": entries}, capsys)
    assert kids == {"min", "max", "e-low", "e-high"} and skipped == []


@pytest.mark.parametrize(
    ("label", "entry", "reason"),
    [
        ("e3", _rsa_jwk("k", n=_odd_modulus(2048), e=3), "weak_exponent"),
        ("e5", _rsa_jwk("k", n=_odd_modulus(2048), e=5), "weak_exponent"),
        ("e65535", _rsa_jwk("k", n=_odd_modulus(2048), e=65535), "weak_exponent"),
        ("even", _rsa_jwk("k", n=_odd_modulus(2048), e=65538), "weak_exponent"),
        ("huge-e", _rsa_jwk("k", n=_odd_modulus(2048), e=2**64 + 1), "weak_exponent"),
        ("even-n", _rsa_jwk("k", n=_odd_modulus(2048) + 1), "invalid_modulus"),
        ("1024-bit", _rsa_jwk("k", n=_odd_modulus(1024)), "modulus_size"),
        ("2047-bit", _rsa_jwk("k", n=_odd_modulus(2047)), "modulus_size"),
        ("8193-bit", _rsa_jwk("k", n=_odd_modulus(8193)), "modulus_size"),
        ("16384-bit", _rsa_jwk("k", n=_odd_modulus(16384)), "modulus_size"),
        ("not-base64", {**_rsa_jwk("k", n=_odd_modulus(2048)), "n": "***"}, "invalid_key"),
        ("missing-e", {k: v for k, v in _rsa_jwk("k", n=_odd_modulus(2048)).items() if k != "e"}, "invalid_key"),
    ],
)
def test_parse_jwks_skips_unsafe_rsa_keys(label: str, entry: dict[str, Any], reason: str, capsys: pytest.CaptureFixture[str]) -> None:
    good = _rsa_jwk("good", n=_odd_modulus(2048))
    kids, skipped = _skipped({"keys": [good, entry]}, capsys)
    assert kids == {"good"}
    assert [e["reason"] for e in skipped] == [reason]
    assert skipped[0]["level"] == "warn"
    assert set(skipped[0]) <= {"ts", "level", "event", "reason"}  # no kid, no key material


@pytest.mark.parametrize("member", ["d", "p", "q", "dp", "dq", "qi", "oth"])
def test_parse_jwks_skips_rsa_keys_with_private_members(member: str, rsa_key: SigningKey, capsys: pytest.CaptureFixture[str]) -> None:
    leaked = {**rsa_key.jwk(), "kid": "leaked", member: "AQAB" if member != "oth" else []}
    kids, skipped = _skipped({"keys": [rsa_key.jwk(), leaked]}, capsys)
    assert kids == {"rsa-1"}
    assert [e["reason"] for e in skipped] == ["private_member"]


def test_parse_jwks_skips_ec_keys_that_are_not_p256_or_carry_d(ec_key: SigningKey, capsys: pytest.CaptureFixture[str]) -> None:
    p384 = {**ec_key.jwk(), "kid": "p384", "crv": "P-384"}
    with_d = {**ec_key.jwk(), "kid": "with-d", "d": "AQAB"}
    kids, skipped = _skipped({"keys": [ec_key.jwk(), p384, with_d]}, capsys)
    assert kids == {"ec-1"}
    assert sorted(e["reason"] for e in skipped) == ["curve", "private_member"]


def test_a_jwks_with_only_unsafe_keys_leaves_no_usable_key(issuer: FakeIssuer, clock: FakeClock, rsa_key: SigningKey) -> None:
    weak = _rsa_jwk("rsa-1", n=int.from_bytes(base64.urlsafe_b64decode(rsa_key.jwk()["n"] + "=="), "big"), e=3)
    issuer.keys = []
    issuer.raw[JWKS_PATH] = json.dumps({"keys": [weak]}).encode()
    verifier, keys = make_verifier(issuer, clock)
    assert run(keys.refresh()) is True  # a well-formed JWKS, but nothing in it is usable
    with pytest.raises(TokenRejected) as rejected:
        verify(verifier, sign_token({"alg": "RS256", "typ": "JWT", "kid": "rsa-1"}, {}, rsa_key))
    assert rejected.value.reason == "unknown_kid"
