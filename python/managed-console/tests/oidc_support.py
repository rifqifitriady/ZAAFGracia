"""Helpers shared by the OIDC client tests."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from fake_idp import CLIENT_ID, FakeIdp, b64url
from pki import TestCa

from zaaf_console_managed.oidc import Identity, OidcClient, Tokens, pkce_challenge
from zaaf_console_managed.settings import OidcSettings

T = TypeVar("T")
REDIRECT = "https://console.example.com/auth/callback"
VERIFIER = "v" * 64


def run(coro: Awaitable[T]) -> T:
    return asyncio.run(coro)  # type: ignore[arg-type]


def make(
    idp: FakeIdp,
    *,
    secret: str | None = None,
    clock: Callable[[], float] = time.time,
    algorithms: tuple[str, ...] = ("RS256", "ES256"),
    ca_file: Any = ...,
    **overrides: Any,
) -> OidcClient:
    settings = OidcSettings(
        issuer=overrides.pop("issuer", idp.issuer), client_id=CLIENT_ID, client_secret_file=None,
        scopes=("openid", "offline_access"), extra_authorize_params=overrides.pop("extra", {}),
        ca_file=idp.ca_file if ca_file is ... else ca_file, algorithms=algorithms,
    )
    return OidcClient(
        settings, redirect_uri=REDIRECT, post_logout_redirect_uri="https://console.example.com/", client_secret=secret, clock=clock
    )


async def sign_in(client: OidcClient, idp: FakeIdp, **claims: Any) -> tuple[Tokens, Identity]:
    url = await client.authorization_url(state="st", nonce="nn", challenge=pkce_challenge(VERIFIER))
    callback = idp.authorize(url, **claims)
    return await client.exchange_code(callback["code"], VERIFIER, "nn")


class Ticker:
    """A monotonic clock the tests move by hand (the client's `_monotonic`)."""

    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def hand_clocked(client: OidcClient) -> Ticker:
    ticker = Ticker()
    client._monotonic = ticker  # noqa: SLF001 - the client keeps no public hook for its fetch schedule
    return ticker


def hmac_token(claims: dict[str, Any], secret: bytes, kid: str = "rsa-1") -> str:
    """A real HS256 token (the classic key-confusion forgery uses the public key as the secret)."""
    signing_input = f"{b64url(json.dumps({'alg': 'HS256', 'kid': kid}).encode())}.{b64url(json.dumps(claims).encode())}".encode()
    return f"{signing_input.decode()}.{b64url(hmac.new(secret, signing_input, hashlib.sha256).digest())}"


def id_claims(idp: FakeIdp, **changes: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {"iss": idp.issuer, "aud": CLIENT_ID, "sub": "alice", "iat": now, "exp": now + 300, "nonce": "nn", **changes}
    return {k: v for k, v in claims.items() if v is not None}


def other_ca(directory: Any) -> TestCa:
    return TestCa(directory, "Another console test CA")
