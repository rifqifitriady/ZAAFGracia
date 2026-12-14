"""Bearer-token verification against one OIDC issuer (spec §3).

`IdpClient` fetches discovery and JWKS (HTTPS only, verified, no redirects, 5 s, size caps).
`KeyCache` keeps the signing keys: refreshed when older than 300 s, usable for at most 900 s after
the last successful fetch, one refresh at a time (singleflight) and at most one fetch per 30 s.
`TokenVerifier` runs the checks of spec §3 in order. The precise rejection reason is only logged.
"""

from __future__ import annotations

import asyncio
import json
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Request

from gateway_control.logs import log
from gateway_control.problems import Problem
from gateway_control.services import get_services
from gateway_control.settings import OidcSettings

MAX_TOKEN_BYTES = 8192
CLOCK_SKEW_SECONDS = 30
JWKS_REFRESH_SECONDS = 300.0
JWKS_MAX_STALE_SECONDS = 900.0
DISCOVERY_REFRESH_SECONDS = 3600.0
MIN_FETCH_INTERVAL_SECONDS = 30.0
FETCH_TIMEOUT_SECONDS = 5.0
DISCOVERY_CAP_BYTES = 64 * 1024
JWKS_CAP_BYTES = 256 * 1024
TOKEN_TYPES = ("JWT", "at+jwt")
KEY_TYPES = {"RS256": "RSA", "ES256": "EC"}


class AuthenticationRequired(Exception):
    """No Authorization header."""


class TokenRejected(Exception):
    """The token is not acceptable. `reason` is for the log only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class IdpUnavailable(Exception):
    """No signing keys younger than 900 s."""


class FetchFailed(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Principal:
    issuer: str
    subject: str
    claims: dict[str, Any] = field(repr=False)


class IdpClient:
    """GETs one JSON object from the IdP."""

    def __init__(self, oidc: OidcSettings) -> None:
        if oidc.ca_file is not None:
            self._verify: ssl.SSLContext | bool = ssl.create_default_context(cafile=str(oidc.ca_file))
        else:
            self._verify = True

    async def fetch(self, url: str, cap: int) -> dict[str, Any]:
        if not url.startswith("https://"):
            raise FetchFailed("not_https")
        try:
            raw = await asyncio.wait_for(self._get(url, cap), FETCH_TIMEOUT_SECONDS)
        except FetchFailed:
            raise
        except (httpx2.HTTPError, ssl.SSLError, OSError, TimeoutError) as error:
            raise FetchFailed("unreachable") from error
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise FetchFailed("not_json") from error
        if not isinstance(value, dict):
            raise FetchFailed("not_json")
        return value

    async def _get(self, url: str, cap: int) -> bytes:
        async with httpx2.AsyncClient(
            verify=self._verify, follow_redirects=False, timeout=FETCH_TIMEOUT_SECONDS, trust_env=False
        ) as client:
            async with client.stream("GET", url, headers={"Accept": "application/json"}) as response:
                if response.status_code != 200:
                    raise FetchFailed("status")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > cap:
                        raise FetchFailed("too_large")
                return bytes(body)


def parse_jwks(document: dict[str, Any]) -> dict[tuple[str, str], Any]:
    """Usable public keys by (kid, alg): RSA >= 2048 bits for RS256, EC P-256 for ES256."""
    entries = document.get("keys")
    if not isinstance(entries, list):
        raise FetchFailed("jwks_invalid")
    keys: dict[tuple[str, str], Any] = {}
    for entry in entries:
        if not isinstance(entry, dict) or "d" in entry:
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid or entry.get("use", "sig") != "sig":
            continue
        for alg, kty in KEY_TYPES.items():
            if entry.get("kty") != kty or entry.get("alg", alg) != alg:
                continue
            if kty == "EC" and entry.get("crv") != "P-256":
                continue
            try:
                key = jwt.PyJWK(entry, algorithm=alg).key
            except (jwt.PyJWTError, ValueError, TypeError, KeyError):
                continue
            if isinstance(key, rsa.RSAPublicKey) and key.key_size < 2048:
                continue
            keys[(kid, alg)] = key
    return keys


class KeyCache:
    def __init__(
        self,
        oidc: OidcSettings,
        *,
        clock: Callable[[], float] = time.monotonic,
        client: IdpClient | None = None,
    ) -> None:
        self._oidc = oidc
        self._clock = clock
        self._client = client or IdpClient(oidc)
        self._jwks_uri: str | None = None
        self._discovered_at = 0.0
        self._keys: dict[tuple[str, str], Any] = {}
        self._fetched_at: float | None = None
        self._last_attempt: float | None = None
        self._inflight: asyncio.Task[bool] | None = None

    def usable(self) -> bool:
        return self._fetched_at is not None and self._clock() - self._fetched_at <= JWKS_MAX_STALE_SECONDS

    def _may_fetch(self) -> bool:
        return self._last_attempt is None or self._clock() - self._last_attempt >= MIN_FETCH_INTERVAL_SECONDS

    def _due(self) -> bool:
        return self._fetched_at is None or self._clock() - self._fetched_at >= JWKS_REFRESH_SECONDS

    async def refresh(self) -> bool:
        """Fetches now, or joins the fetch already running. True when keys were replaced."""
        if self._inflight is None:
            task = asyncio.get_running_loop().create_task(self._refresh())
            self._inflight = task
            task.add_done_callback(self._clear_inflight)
        return await asyncio.shield(self._inflight)

    def _clear_inflight(self, task: asyncio.Task[bool]) -> None:
        if self._inflight is task:
            self._inflight = None

    async def ensure_ready(self) -> bool:
        """For readiness: refreshes when due (at most once per 30 s) and reports usability."""
        if self._inflight is not None or (self._due() and self._may_fetch()):
            await self.refresh()
        return self.usable()

    async def key_for(self, kid: str, alg: str) -> Any:
        await self.ensure_ready()
        if not self.usable():
            raise IdpUnavailable()
        key = self._keys.get((kid, alg))
        if key is None and (self._inflight is not None or self._may_fetch()):
            await self.refresh()
            if not self.usable():
                raise IdpUnavailable()
            key = self._keys.get((kid, alg))
        if key is None:
            raise TokenRejected("unknown_kid")
        return key

    async def _refresh(self) -> bool:
        self._last_attempt = self._clock()
        try:
            if self._jwks_uri is None or self._clock() - self._discovered_at >= DISCOVERY_REFRESH_SECONDS:
                discovery = await self._client.fetch(self._oidc.discovery_url, DISCOVERY_CAP_BYTES)
                jwks_uri = discovery.get("jwks_uri")
                if (
                    discovery.get("issuer") != self._oidc.issuer
                    or not isinstance(jwks_uri, str)
                    or not jwks_uri.startswith("https://")
                ):
                    log("oidc_discovery_invalid", level="warn")
                    return False
                self._jwks_uri, self._discovered_at = jwks_uri, self._clock()
            keys = parse_jwks(await self._client.fetch(self._jwks_uri, JWKS_CAP_BYTES))
        except FetchFailed as error:
            log("oidc_fetch_failed", level="warn", reason=error.reason)
            return False
        self._keys, self._fetched_at = keys, self._clock()
        return True


class TokenVerifier:
    def __init__(self, oidc: OidcSettings, keys: KeyCache) -> None:
        self._oidc = oidc
        self._keys = keys

    async def verify(self, authorization: str | None) -> Principal:
        token = _bearer_token(authorization)
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as error:
            raise TokenRejected("malformed") from error
        alg = header.get("alg")
        if alg not in self._oidc.algorithms:
            raise TokenRejected("alg_not_allowed")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise TokenRejected("malformed")
        if "typ" in header and header["typ"] not in TOKEN_TYPES:
            raise TokenRejected("malformed")
        if "crit" in header:
            raise TokenRejected("malformed")
        key = await self._keys.key_for(kid, alg)
        claims = _decode(token, key, alg, self._oidc)
        subject = claims.get("sub")
        if not isinstance(subject, str) or not 1 <= len(subject) <= 255:
            raise TokenRejected("missing_claim")
        return Principal(issuer=self._oidc.issuer, subject=subject, claims=claims)


def _bearer_token(authorization: str | None) -> str:
    if authorization is None or not authorization.strip():
        raise AuthenticationRequired()
    scheme, _, token = authorization.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or " " in token:
        raise TokenRejected("malformed")
    if len(token.encode()) > MAX_TOKEN_BYTES:
        raise TokenRejected("too_large")
    return token


def _decode(token: str, key: Any, alg: str, oidc: OidcSettings) -> dict[str, Any]:
    try:
        return jwt.decode(
            token,
            key=key,
            algorithms=[alg],
            audience=oidc.audience,
            issuer=oidc.issuer,
            leeway=CLOCK_SKEW_SECONDS,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except jwt.InvalidSignatureError as error:
        raise TokenRejected("bad_signature") from error
    except jwt.ExpiredSignatureError as error:
        raise TokenRejected("expired") from error
    except jwt.ImmatureSignatureError as error:
        raise TokenRejected("not_yet_valid") from error
    except jwt.InvalidIssuerError as error:
        raise TokenRejected("issuer_mismatch") from error
    except jwt.InvalidAudienceError as error:
        raise TokenRejected("audience_mismatch") from error
    except jwt.MissingRequiredClaimError as error:
        raise TokenRejected("missing_claim") from error
    except jwt.PyJWTError as error:
        raise TokenRejected("malformed") from error


async def require_principal(request: Request) -> Principal:
    """FastAPI dependency: 401 `authentication_required` / `invalid_token`, 503 `idp_unavailable`."""
    services = get_services(request)
    try:
        principal = await services.verifier.verify(request.headers.get("authorization"))
    except AuthenticationRequired:
        raise Problem(401, "authentication_required", "Authentication is required.",
                      headers={"WWW-Authenticate": "Bearer"}) from None
    except TokenRejected as rejected:
        log("token_rejected", request_id=request.state.request_id, reason=rejected.reason)
        raise Problem(401, "invalid_token", "The access token is not valid.",
                      headers={"WWW-Authenticate": 'Bearer error="invalid_token"'}) from None
    except IdpUnavailable:
        raise Problem(503, "idp_unavailable", "The identity provider is unavailable.") from None
    request.state.actor = principal.subject
    return principal
