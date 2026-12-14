"""Bearer-token verification against one OIDC issuer (spec §3).

`IdpClient` fetches discovery and JWKS (HTTPS only, verified, no redirects, 5 s, size caps).
`KeyCache` keeps the signing keys: refreshed when older than 300 s, usable for at most 900 s after
the last successful fetch, one refresh at a time (singleflight) and at most one fetch per 30 s.
`TokenVerifier` runs the checks of spec §3 in order. The precise rejection reason is only logged.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx2
import jwt
from fastapi import Request

from gateway_control.logs import log
from gateway_control.problems import Problem, is_clean_text
from gateway_control.services import get_services
from gateway_control.settings import OidcSettings, is_valid_https_url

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
        if not is_valid_https_url(url):
            raise FetchFailed("invalid_url")
        try:
            raw = await asyncio.wait_for(self._get(url, cap), FETCH_TIMEOUT_SECONDS)
        except FetchFailed:
            raise
        except Exception as error:  # noqa: BLE001 - httpx2 errors, TLS, OSError, timeouts and anyio's ExceptionGroup alike
            raise FetchFailed("unreachable") from error
        try:
            value = json.loads(raw)
        except Exception as error:  # noqa: BLE001 - invalid UTF-8, invalid JSON, nesting too deep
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


PRIVATE_MEMBERS = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth"})
MIN_RSA_BITS = 2048
MAX_RSA_BITS = 8192
MIN_RSA_EXPONENT = 65537
MAX_RSA_EXPONENT = 2**64
BASE64URL_RE = re.compile(r"[A-Za-z0-9_-]+")


def _base64url_int(value: Any) -> int | None:
    if not isinstance(value, str) or not BASE64URL_RE.fullmatch(value):
        return None
    try:
        return int.from_bytes(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)), "big")
    except ValueError:
        return None


def _rsa_problem(entry: dict[str, Any]) -> str | None:
    """Why this RSA JWK is refused (the same rule as V4 `gateway-policy`: odd e in [65537, 2^64),
    odd n of 2048 to 8192 bits), or None."""
    n, e = _base64url_int(entry.get("n")), _base64url_int(entry.get("e"))
    if n is None or e is None:
        return "invalid_key"
    if e % 2 == 0 or not MIN_RSA_EXPONENT <= e < MAX_RSA_EXPONENT:
        return "weak_exponent"
    if n % 2 == 0:
        return "invalid_modulus"
    if not MIN_RSA_BITS <= n.bit_length() <= MAX_RSA_BITS:
        return "modulus_size"
    return None


def parse_jwks(document: dict[str, Any]) -> dict[tuple[str, str], Any]:
    """Usable public keys by (kid, alg): RSA for RS256, EC P-256 for ES256.

    A key is skipped, with an `oidc_jwk_skipped` event that names a reason and no key material, when
    it has any private member, a weak RSA exponent, an RSA modulus outside 2048-8192 bits or an EC
    curve other than P-256. Entries for other uses or algorithms are skipped silently."""
    entries = document.get("keys")
    if not isinstance(entries, list):
        raise FetchFailed("jwks_invalid")
    keys: dict[tuple[str, str], Any] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid or entry.get("use", "sig") != "sig":
            continue
        for alg, kty in KEY_TYPES.items():
            if entry.get("kty") != kty or entry.get("alg", alg) != alg:
                continue
            problem: str | None = None
            if PRIVATE_MEMBERS & entry.keys():
                problem = "private_member"
            elif kty == "EC" and entry.get("crv") != "P-256":
                problem = "curve"
            elif kty == "RSA":
                problem = _rsa_problem(entry)
            if problem is not None:
                log("oidc_jwk_skipped", level="warn", reason=problem)
                continue
            try:
                key = jwt.PyJWK(entry, algorithm=alg).key
            except (jwt.PyJWTError, ValueError, TypeError, KeyError):
                log("oidc_jwk_skipped", level="warn", reason="invalid_key")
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
                    or not is_valid_https_url(jwks_uri)
                ):
                    log("oidc_discovery_invalid", level="warn")
                    return False
                self._jwks_uri, self._discovered_at = jwks_uri, self._clock()
            keys = parse_jwks(await self._client.fetch(self._jwks_uri, JWKS_CAP_BYTES))
        except FetchFailed as error:
            log("oidc_fetch_failed", level="warn", reason=error.reason)
            return False
        except Exception:  # noqa: BLE001 - whatever else goes wrong, the IdP counts as unavailable
            log("oidc_fetch_failed", level="warn", reason="internal")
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
        if not isinstance(subject, str) or not 1 <= len(subject) <= 255 or not is_clean_text(subject):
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
