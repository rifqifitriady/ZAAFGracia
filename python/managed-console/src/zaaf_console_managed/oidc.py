"""The OIDC relying party (spec D2, §5.2): discovery, the authorization URL (code flow with PKCE
S256), the code exchange, ID token checks, refresh and the end-session URL.

The access token is opaque here: it goes to the control plane, which verifies it. The ID token is
checked at sign-in and kept only to hint the IdP's logout. IdP text is never echoed: a failure is
one of the exception classes below and the caller maps it to a fixed code.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus, urlencode, urlsplit

import httpx2
import jwt

from zaaf_console_managed.logs import log
from zaaf_console_managed.settings import OidcSettings

FETCH_TIMEOUT_SECONDS = 5.0
DISCOVERY_CAP_BYTES = 64 * 1024
JWKS_CAP_BYTES = 256 * 1024
TOKEN_CAP_BYTES = 128 * 1024
MAX_ACCESS_TOKEN_BYTES = 8192  # the control plane refuses anything larger
CLOCK_SKEW_SECONDS = 30
DISCOVERY_REFRESH_SECONDS = 3600.0
DISCOVERY_STALE_GRACE_SECONDS = 900.0  # an expired document is still served this long when the refetch fails
MAX_ID_TOKEN_HINT_BYTES = 8192  # a longer hint would make the logout URL too long for browsers and proxies
JWKS_REFRESH_SECONDS = 300.0
JWKS_MAX_STALE_SECONDS = 900.0
MIN_FETCH_INTERVAL_SECONDS = 30.0
DEFAULT_EXPIRES_IN = 300
KEY_TYPES = {"RS256": "RSA", "ES256": "EC"}
PRIVATE_MEMBERS = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth"})
BASE64URL_RE = re.compile(r"[A-Za-z0-9_-]+")


class IdpUnavailable(Exception):
    """The IdP did not answer usefully (network, TLS, 5xx, bad JSON, no usable keys)."""


class IdpRejected(Exception):
    """The IdP answered and said no (an invalid or used code, a revoked refresh token)."""


class IdTokenInvalid(Exception):
    """The ID token failed a check. `reason` is for the log only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Tokens:
    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    id_token: str | None = field(repr=False)
    access_expires_at: float


@dataclass(frozen=True)
class Identity:
    subject: str
    display: str
    auth_time: int | None


@dataclass(frozen=True)
class Discovery:
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    end_session_endpoint: str | None


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


# Controls, bidirectional controls and marks, line separators, the byte order mark and lone surrogates
# (which cannot be written as UTF-8) are replaced.
_REPLACED_RANGES = ((0, 0x1F), (0x7F, 0x9F), (0x061C, 0x061C), (0x200E, 0x200F), (0x2028, 0x202E), (0x2066, 0x2069),
                    (0xD800, 0xDFFF), (0xFEFF, 0xFEFF))


def clean_display(text: str) -> str:
    """Untrusted text kept short and free of control characters (the SPA renders it as text only)."""
    cleaned = "".join("\ufffd" if any(low <= ord(c) <= high for low, high in _REPLACED_RANGES) else c for c in text)
    return cleaned[:128]


def _https(url: Any) -> str:
    if not isinstance(url, str):
        raise IdpUnavailable("discovery_invalid")
    try:
        parts = urlsplit(url)
    except ValueError as error:  # e.g. an unterminated IPv6 literal
        raise IdpUnavailable("discovery_invalid") from error
    if (
        parts.scheme != "https"
        or not parts.hostname
        or "@" in parts.netloc  # credentials in a URL the browser is sent to
        or parts.fragment
        or any(ord(c) < 32 or ord(c) == 127 or c == " " for c in url)
    ):
        raise IdpUnavailable("discovery_invalid")
    return url


def _utf8_size(text: str) -> int | None:
    """The size of `text` as UTF-8, or None when it cannot be written (a lone surrogate)."""
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def _base64url_int(value: Any) -> int | None:
    if not isinstance(value, str) or not BASE64URL_RE.fullmatch(value):
        return None
    try:
        return int.from_bytes(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)), "big")
    except ValueError:
        return None


def parse_jwks(document: dict[str, Any]) -> dict[tuple[str, str], Any]:
    """Usable public keys by (kid, alg): RSA 2048 to 8192 bits for RS256, EC P-256 for ES256."""
    entries = document.get("keys")
    if not isinstance(entries, list):
        raise IdpUnavailable("jwks_invalid")
    keys: dict[tuple[str, str], Any] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid or entry.get("use", "sig") != "sig" or PRIVATE_MEMBERS & entry.keys():
            continue
        for alg, kty in KEY_TYPES.items():
            if entry.get("kty") != kty or entry.get("alg", alg) != alg:
                continue
            if kty == "EC" and entry.get("crv") != "P-256":
                continue
            if kty == "RSA":
                n, e = _base64url_int(entry.get("n")), _base64url_int(entry.get("e"))
                if n is None or e is None or e % 2 == 0 or e < 65537 or not 2048 <= n.bit_length() <= 8192:
                    continue
            try:
                keys[(kid, alg)] = jwt.PyJWK(entry, algorithm=alg).key
            except (jwt.PyJWTError, ValueError, TypeError, KeyError):
                continue
    return keys


class OidcClient:
    def __init__(
        self,
        settings: OidcSettings,
        *,
        redirect_uri: str,
        post_logout_redirect_uri: str,
        client_secret: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._redirect_uri = redirect_uri
        self._post_logout = post_logout_redirect_uri
        self._secret = client_secret
        self._clock = clock
        self._verify: ssl.SSLContext | bool = (
            ssl.create_default_context(cafile=str(settings.ca_file)) if settings.ca_file is not None else True
        )
        self._discovery: Discovery | None = None
        self._discovered_at = 0.0
        self._discovery_attempt: float | None = None
        self._discovery_failure: str | None = None  # the reason of the last failed fetch, until one succeeds
        self._discovery_lock = asyncio.Lock()
        self._keys: dict[tuple[str, str], Any] = {}
        self._keys_at: float | None = None
        self._last_attempt: float | None = None
        self._lock = asyncio.Lock()
        self._monotonic = time.monotonic

    # --- HTTP ---------------------------------------------------------------------------------

    def _client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(verify=self._verify, follow_redirects=False, timeout=FETCH_TIMEOUT_SECONDS, trust_env=False)

    async def _read(self, method: str, url: str, cap: int, **kwargs: Any) -> tuple[int, bytes]:
        # `identity`: the cap then counts the bytes on the wire, and no body can inflate past it while decoding.
        kwargs["headers"] = {"Accept-Encoding": "identity", **kwargs.get("headers", {})}

        async def run() -> tuple[int, bytes]:
            async with self._client() as client:
                async with client.stream(method, url, **kwargs) as response:
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > cap:
                            raise IdpUnavailable("too_large")
                    return response.status_code, bytes(body)

        try:
            return await asyncio.wait_for(run(), FETCH_TIMEOUT_SECONDS)
        except IdpUnavailable:
            raise
        except Exception as error:  # noqa: BLE001 - httpx2 errors, TLS, OSError, timeouts and anyio's ExceptionGroup alike
            raise IdpUnavailable("unreachable") from error

    @staticmethod
    def _json_object(body: bytes) -> dict[str, Any]:
        try:
            value = json.loads(body)
        except Exception as error:  # noqa: BLE001 - invalid UTF-8, invalid JSON, nesting too deep
            raise IdpUnavailable("not_json") from error
        if not isinstance(value, dict):
            raise IdpUnavailable("not_json")
        return value

    # --- discovery and keys ---------------------------------------------------------------------

    async def discovery(self) -> Discovery:
        """The IdP's endpoints: fetched once, refreshed hourly. One fetch at a time; after a failure no
        new fetch is made for 30 s (the same reason is raised), and an expired document keeps being served
        for 15 more minutes while the IdP is unreachable."""
        if self._discovery is not None and self._monotonic() - self._discovered_at < DISCOVERY_REFRESH_SECONDS:
            return self._discovery
        async with self._discovery_lock:
            now = self._monotonic()
            if self._discovery is not None and now - self._discovered_at < DISCOVERY_REFRESH_SECONDS:
                return self._discovery
            cooling = self._discovery_attempt is not None and now - self._discovery_attempt < MIN_FETCH_INTERVAL_SECONDS
            if not (cooling and self._discovery_failure is not None):
                self._discovery_attempt = now
                try:
                    self._discovery = await self._fetch_discovery()
                except IdpUnavailable as error:
                    self._discovery_failure = str(error)
                    if self._discovery is not None:
                        log("oidc_discovery_stale", level="warn", reason=self._discovery_failure)
                else:
                    self._discovery_failure = None
                    self._discovered_at = self._monotonic()
                    return self._discovery
            if self._discovery is not None and now - self._discovered_at < DISCOVERY_REFRESH_SECONDS + DISCOVERY_STALE_GRACE_SECONDS:
                return self._discovery
            raise IdpUnavailable(self._discovery_failure or "discovery_invalid")

    async def _fetch_discovery(self) -> Discovery:
        url = self._settings.issuer.rstrip("/") + "/.well-known/openid-configuration"
        status, body = await self._read("GET", url, DISCOVERY_CAP_BYTES, headers={"Accept": "application/json"})
        if status != 200:
            raise IdpUnavailable("status")
        document = self._json_object(body)
        if document.get("issuer") != self._settings.issuer:
            log("oidc_discovery_invalid", level="warn", reason="issuer_mismatch")
            raise IdpUnavailable("discovery_invalid")
        end_session = document.get("end_session_endpoint")
        return Discovery(
            authorization_endpoint=_https(document.get("authorization_endpoint")),
            token_endpoint=_https(document.get("token_endpoint")),
            jwks_uri=_https(document.get("jwks_uri")),
            end_session_endpoint=_https(end_session) if end_session is not None else None,
        )

    def keys_usable(self) -> bool:
        return self._keys_at is not None and self._monotonic() - self._keys_at <= JWKS_MAX_STALE_SECONDS

    async def _refresh_keys(self) -> None:
        self._last_attempt = self._monotonic()
        discovery = await self.discovery()
        status, body = await self._read("GET", discovery.jwks_uri, JWKS_CAP_BYTES, headers={"Accept": "application/json"})
        if status != 200:
            raise IdpUnavailable("status")
        keys = parse_jwks(self._json_object(body))
        if not keys:  # an IdP that serves an empty or unusable set must not displace keys that work
            raise IdpUnavailable("jwks_invalid")
        self._keys = keys
        self._keys_at = self._monotonic()

    async def ensure_ready(self) -> bool:
        """For readiness: fetch discovery and keys when due (at most once per 30 s); report usability."""
        async with self._lock:
            now = self._monotonic()
            due = self._keys_at is None or now - self._keys_at >= JWKS_REFRESH_SECONDS
            if due and (self._last_attempt is None or now - self._last_attempt >= MIN_FETCH_INTERVAL_SECONDS):
                try:
                    await self._refresh_keys()
                except IdpUnavailable as error:
                    log("oidc_fetch_failed", level="warn", reason=str(error))
        return self.keys_usable()

    async def _key_for(self, kid: str, alg: str) -> Any:
        await self.ensure_ready()
        if not self.keys_usable():
            raise IdpUnavailable("no_keys")
        key = self._keys.get((kid, alg))
        if key is None:
            async with self._lock:
                if self._last_attempt is None or self._monotonic() - self._last_attempt >= MIN_FETCH_INTERVAL_SECONDS:
                    await self._refresh_keys()
                key = self._keys.get((kid, alg))
        if key is None:
            raise IdTokenInvalid("unknown_kid")
        return key

    # --- sign-in ---------------------------------------------------------------------------------

    async def authorization_url(self, *, state: str, nonce: str, challenge: str, step_up: bool = False) -> str:
        discovery = await self.discovery()
        params: dict[str, str] = {
            **self._settings.extra_authorize_params,
            "response_type": "code",
            "client_id": self._settings.client_id,
            "redirect_uri": self._redirect_uri,
            "scope": " ".join(self._settings.scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if step_up:
            # Spec D5. `prompt` and `max_age` are reserved names: the operator's extra parameters cannot set them.
            params["prompt"] = "login"
            params["max_age"] = "0"
        separator = "&" if urlsplit(discovery.authorization_endpoint).query else "?"
        return discovery.authorization_endpoint + separator + urlencode(params)

    def _client_auth(self) -> tuple[dict[str, str], dict[str, str]]:
        """(form fields, headers): a confidential client uses HTTP Basic, a public client sends its id."""
        if self._secret is None:
            return {"client_id": self._settings.client_id}, {}
        credentials = f"{quote_plus(self._settings.client_id)}:{quote_plus(self._secret)}"
        return {}, {"Authorization": "Basic " + base64.b64encode(credentials.encode()).decode()}

    async def _token_request(self, form: dict[str, str]) -> dict[str, Any]:
        discovery = await self.discovery()
        auth_form, headers = self._client_auth()
        status, body = await self._read(
            "POST", discovery.token_endpoint, TOKEN_CAP_BYTES,
            data={**form, **auth_form}, headers={"Accept": "application/json", **headers},
        )
        if status in (400, 401):
            raise IdpRejected()
        if status != 200:
            raise IdpUnavailable("status")
        return self._json_object(body)

    def _tokens(self, response: dict[str, Any], previous_refresh: str | None = None, *, keep_id_token: bool = True) -> Tokens:
        access = response.get("access_token")
        token_type = response.get("token_type")
        if (
            not isinstance(access, str)
            or not access
            or _utf8_size(access) is None
            or _utf8_size(access) > MAX_ACCESS_TOKEN_BYTES  # type: ignore[operator]
            or not isinstance(token_type, str)
            or token_type.lower() != "bearer"
        ):
            raise IdpRejected()
        expires_in = response.get("expires_in", DEFAULT_EXPIRES_IN)
        if isinstance(expires_in, bool) or not isinstance(expires_in, int) or expires_in < 1:
            expires_in = DEFAULT_EXPIRES_IN
        refresh = response.get("refresh_token")
        id_token = response.get("id_token")
        return Tokens(
            access_token=access,
            refresh_token=refresh if isinstance(refresh, str) and refresh else previous_refresh,
            id_token=id_token if keep_id_token and isinstance(id_token, str) and id_token else None,
            access_expires_at=self._clock() + min(expires_in, 86400),
        )

    async def exchange_code(self, code: str, verifier: str, nonce: str) -> tuple[Tokens, Identity]:
        response = await self._token_request(
            {"grant_type": "authorization_code", "code": code, "redirect_uri": self._redirect_uri, "code_verifier": verifier}
        )
        tokens = self._tokens(response)
        if tokens.id_token is None:
            raise IdTokenInvalid("missing_id_token")
        return tokens, await self.verify_id_token(tokens.id_token, nonce)

    async def verify_id_token(self, token: str, nonce: str) -> Identity:
        """Checks the token and returns who signed in. `exp`, `iat` and `nbf` are judged by PyJWT against
        the real clock, not against the `clock` given to the constructor."""
        if not nonce:  # fail closed: an empty expectation would match a token that carries an empty nonce
            raise IdTokenInvalid("nonce_mismatch")
        try:
            header = jwt.get_unverified_header(token)
        except (jwt.PyJWTError, UnicodeError) as error:  # UnicodeError: a lone surrogate in the text
            raise IdTokenInvalid("malformed") from error
        alg, kid = header.get("alg"), header.get("kid")
        if alg not in self._settings.algorithms or not isinstance(kid, str) or not kid or "crit" in header:
            raise IdTokenInvalid("alg_not_allowed")
        key = await self._key_for(kid, alg)
        try:
            claims = jwt.decode(
                token, key=key, algorithms=[alg], audience=self._settings.client_id, issuer=self._settings.issuer,
                leeway=CLOCK_SKEW_SECONDS, options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as error:
            raise IdTokenInvalid(type(error).__name__) from error
        audience = claims.get("aud")
        authorized_party = claims.get("azp")  # OIDC Core 3.1.3.7: required with several audiences, and when present it is us
        if authorized_party != self._settings.client_id and (authorized_party is not None or (isinstance(audience, list) and len(audience) > 1)):
            raise IdTokenInvalid("azp_mismatch")
        found = claims.get("nonce")
        # surrogatepass: a lone surrogate in a signed claim must end as a mismatch, not as a UnicodeEncodeError
        if not isinstance(found, str) or not hmac.compare_digest(
            found.encode("utf-8", "surrogatepass"), nonce.encode("utf-8", "surrogatepass")
        ):
            raise IdTokenInvalid("nonce_mismatch")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not 1 <= len(subject) <= 255 or _utf8_size(subject) is None:
            raise IdTokenInvalid("missing_claim")
        shown = next((claims[k] for k in ("preferred_username", "email") if isinstance(claims.get(k), str) and claims[k]), subject)
        auth_time = claims.get("auth_time")
        return Identity(subject, clean_display(shown), auth_time if isinstance(auth_time, int) and not isinstance(auth_time, bool) else None)

    # --- session lifetime -------------------------------------------------------------------------

    async def refresh(self, refresh_token: str) -> Tokens:
        response = await self._token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})
        # A refreshed ID token, if the IdP sends one, is not verified here, so it is not handed on: the
        # only ID token the console keeps is the one verified at sign-in.
        return self._tokens(response, previous_refresh=refresh_token, keep_id_token=False)

    async def end_session_url(self, id_token: str | None) -> str | None:
        """The IdP's logout URL with `id_token_hint` and `post_logout_redirect_uri`, or None."""
        try:
            discovery = await self.discovery()
        except IdpUnavailable:
            return None
        if discovery.end_session_endpoint is None:
            return None
        params = {"post_logout_redirect_uri": self._post_logout, "client_id": self._settings.client_id}
        size = _utf8_size(id_token) if id_token is not None else None
        if id_token is not None and size is not None and size <= MAX_ID_TOKEN_HINT_BYTES:
            params["id_token_hint"] = id_token
        separator = "&" if urlsplit(discovery.end_session_endpoint).query else "?"
        return discovery.end_session_endpoint + separator + urlencode(params)
