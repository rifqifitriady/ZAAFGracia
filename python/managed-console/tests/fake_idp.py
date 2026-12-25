"""A fake OIDC identity provider for the tests: discovery, JWKS, the token endpoint (authorization
code with PKCE, refresh with rotation) and `authorize()`, which plays the user's browser at the IdP.

It speaks HTTPS on 127.0.0.1 with a certificate from the test CA. Keys are generated at test time.
Every tamper the spec lists (§18) is a switch here: `id_overrides`, `id_header`, `available`,
`fail_refresh`, `delay`, `drip`. Beyond the spec's list: `raw` replaces the answer of one path with arbitrary
bytes and headers (oversized, redirected or malformed documents), `discovery_overrides`,
`jwks_keys` and `token_overrides` edit the documents field by field.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import ssl
import threading
import time
from collections import Counter
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from pki import TestCa

CLIENT_ID = "zaaf-console"
AUDIENCE = "gateway-control"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _uint(value: int, length: int | None = None) -> str:
    return b64url(value.to_bytes(length or (value.bit_length() + 7) // 8, "big"))


class SigningKey:
    def __init__(self, kid: str, alg: str = "RS256") -> None:
        self.kid, self.alg = kid, alg
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048) if alg == "RS256" else ec.generate_private_key(ec.SECP256R1())

    def jwk(self) -> dict[str, Any]:
        numbers = self.private.public_key().public_numbers()
        if self.alg == "RS256":
            return {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": self.kid, "n": _uint(numbers.n), "e": _uint(numbers.e)}
        return {"kty": "EC", "use": "sig", "alg": "ES256", "kid": self.kid, "crv": "P-256", "x": _uint(numbers.x, 32), "y": _uint(numbers.y, 32)}

    def sign(self, signing_input: bytes) -> bytes:
        if self.alg == "RS256":
            return self.private.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        r, s = decode_dss_signature(self.private.sign(signing_input, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def sign_token(header: dict[str, Any], claims: dict[str, Any], key: SigningKey) -> str:
    signing_input = f"{b64url(json.dumps(header).encode())}.{b64url(json.dumps(claims).encode())}".encode()
    signature = b"" if header.get("alg") in ("none", "HS256") else key.sign(signing_input)
    return f"{signing_input.decode()}.{b64url(signature)}"


class FakeIdp:
    """Serves on https://127.0.0.1:<port>. `secret` makes it a confidential client (HTTP Basic)."""

    def __init__(self, ca: TestCa, key: SigningKey, *, secret: str | None = None, end_session: bool = True) -> None:
        self.key = key
        self.secret = secret
        self.end_session = end_session
        self.available = True
        self.delay = 0.0
        self.drip = 0.0  # seconds between the ten slices of an answer
        self.auth_time_offset = 0  # seconds added to the `auth_time` of a browser sign-in: negative makes a step-up look old
        self.queries: list[dict[str, str]] = []  # the `prompt` and `max_age` of each browser `GET /authorize`, oldest first
        self.fail_refresh = False
        self.rotate_refresh = True
        self.access_expires_in = 3600
        self.auth_time_now: Callable[[], float] = time.time  # the "now" of a sign-in that names no `auth_time` (a test's fake clock)
        self.id_overrides: dict[str, Any] = {}  # claim -> value for the next ID tokens; None removes the claim
        self.id_header: dict[str, Any] = {}
        self.access_claims: dict[str, Any] = {}
        self.login_as: str | None = None  # the user a browser's `GET /authorize` signs in (Playwright drives a real browser)
        self.deny: str | None = None  # an OAuth error code: `GET /authorize` redirects back with it instead of a code
        self.groups: dict[str, list[str]] = {}  # sub -> the `groups` claim of that user's access tokens
        self.discovery_overrides: dict[str, Any] = {}  # field -> value for the discovery document; None removes it
        self.jwks_keys: list[Any] | None = None  # replaces the JWKS `keys` array when set
        self.token_overrides: dict[str, Any] = {}  # field -> value for the token response; None removes it
        self.raw: dict[str, tuple[int, bytes, dict[str, str]]] = {}  # path -> (status, body, headers), any method
        self.requests: Counter[str] = Counter()
        self.request_headers: dict[str, dict[str, str]] = {}  # path -> headers of the latest request, lower-cased names
        self.token_calls: list[dict[str, str]] = []
        self._codes: dict[str, dict[str, Any]] = {}
        self._refresh: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        idp = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, status: int, body: dict[str, Any] | bytes, headers: dict[str, str] | None = None) -> None:
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                if idp.drip:  # a slow trickle: every pause is short, the whole answer is long
                    step = max(1, len(raw) // 10)
                    for start in range(0, len(raw), step):
                        self.wfile.write(raw[start : start + step])
                        self.wfile.flush()
                        time.sleep(idp.drip)
                    return
                self.wfile.write(raw)

            def do_GET(self) -> None:
                idp.requests[self.path] += 1
                idp.request_headers[self.path] = {k.lower(): v for k, v in self.headers.items()}
                if idp.delay:
                    time.sleep(idp.delay)
                parts = urlsplit(self.path)
                # The user's browser pages are not subject to `available`: that switch is the token, discovery and JWKS
                # endpoints going down between the sign-in page and the console's own calls (the browser suite needs the
                # redirect back to the console to happen before the token exchange fails).
                if parts.path in ("/authorize", "/logout") and self.path not in idp.raw:
                    query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
                    status, location = idp.browser_authorize(query) if parts.path == "/authorize" else idp.browser_logout(query)
                    return self._send(status, b"", {"location": location} if location else {})
                if not idp.available:
                    return self._send(503, {})
                if self.path in idp.raw:
                    return self._send(idp.raw[self.path][0], idp.raw[self.path][1], idp.raw[self.path][2])
                if self.path == "/.well-known/openid-configuration":
                    doc = {"issuer": idp.issuer, "authorization_endpoint": idp.issuer + "/authorize",
                           "token_endpoint": idp.issuer + "/token", "jwks_uri": idp.issuer + "/jwks"}
                    if idp.end_session:
                        doc["end_session_endpoint"] = idp.issuer + "/logout"
                    doc.update(idp.discovery_overrides)
                    return self._send(200, {k: v for k, v in doc.items() if v is not None})
                if self.path == "/jwks":
                    return self._send(200, {"keys": idp.jwks_keys if idp.jwks_keys is not None else [idp.key.jwk()]})
                self._send(404, {})

            def do_POST(self) -> None:
                idp.requests[self.path] += 1
                idp.request_headers[self.path] = {k.lower(): v for k, v in self.headers.items()}
                if idp.delay:
                    time.sleep(idp.delay)
                length = int(self.headers.get("content-length", "0"))
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
                if not idp.available:
                    return self._send(503, {})
                if self.path in idp.raw:
                    return self._send(idp.raw[self.path][0], idp.raw[self.path][1], idp.raw[self.path][2])
                if self.path != "/token":
                    return self._send(404, {})
                status, body = idp.token(form, self.headers.get("authorization"))
                self._send(status, body)

        issued = ca.issue("fake-idp", ["127.0.0.1"])
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(issued.cert_file, issued.key_file)
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.httpd.daemon_threads = True
        self.issuer = f"https://127.0.0.1:{self.httpd.server_address[1]}"
        self.ca_file = ca.ca_file
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    # --- the user's browser at the IdP ------------------------------------------------------------

    def authorize(self, url: str, *, sub: str = "alice", auth_time: int | None = None, **claims: Any) -> dict[str, str]:
        """Plays sign-in: validates the authorization request and returns the callback query
        (`code`, `state`). Extra keyword arguments become ID token claims."""
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == self.issuer + "/authorize", url
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        assert self._request_ok(query), query
        return {"code": self._grant(query, sub, auth_time, claims), "state": query["state"]}

    @staticmethod
    def _request_ok(query: dict[str, str]) -> bool:
        return (
            query.get("response_type") == "code" and query.get("code_challenge_method") == "S256" and query.get("client_id") == CLIENT_ID
            and all(query.get(name) for name in ("state", "nonce", "code_challenge", "redirect_uri", "scope"))
        )

    def _grant(self, query: dict[str, str], sub: str, auth_time: int | None, claims: dict[str, Any]) -> str:
        code = secrets.token_urlsafe(16)
        with self._lock:
            self._codes[code] = {
                "challenge": query["code_challenge"], "nonce": query["nonce"], "redirect_uri": query["redirect_uri"], "sub": sub,
                "auth_time": auth_time if auth_time is not None else int(self.auth_time_now()) + self.auth_time_offset, "claims": claims, "query": query,
            }
        return code

    def browser_authorize(self, query: dict[str, str]) -> tuple[int, str | None]:
        """`GET /authorize` as a real browser sees it: the status and the `Location`. `login_as` signs that user
        in, `deny` redirects back with that error instead; with neither set the request is refused (400), like
        a malformed one, so a test that forgot to choose a user fails loudly."""
        if not self._request_ok(query) or (self.login_as is None and self.deny is None):
            return 400, None
        self.queries.append({name: query[name] for name in ("prompt", "max_age") if name in query})
        answer = {"error": self.deny} if self.deny else {"code": self._grant(query, self.login_as or "", None, {})}
        separator = "&" if "?" in query["redirect_uri"] else "?"
        return 302, query["redirect_uri"] + separator + urlencode({**answer, "state": query["state"]})

    def browser_logout(self, query: dict[str, str]) -> tuple[int, str | None]:
        """`GET /logout` (the end-session endpoint): back to `post_logout_redirect_uri` when given, else a plain 200."""
        target = query.get("post_logout_redirect_uri")
        return (302, target) if target else (200, None)

    def mint_access(self, sub: str) -> str:
        """An access token for `sub` without a sign-in, for tests that call the control plane directly."""
        return self._mint("access", sub, None, int(time.time()), {})

    # --- the token endpoint -------------------------------------------------------------------------

    def _client_ok(self, form: dict[str, str], authorization: str | None) -> bool:
        if self.secret is None:
            return form.get("client_id") == CLIENT_ID
        if not authorization or not authorization.startswith("Basic "):
            return False
        # RFC 6749 2.3.1: the id and the secret are form-urlencoded before they are joined and encoded.
        user, _, password = base64.b64decode(authorization[6:]).decode().partition(":")
        return unquote_plus(user) == CLIENT_ID and unquote_plus(password) == self.secret

    def _mint(self, kind: str, sub: str, nonce: str | None, auth_time: int, claims: dict[str, Any]) -> str:
        now = int(time.time())
        if kind == "id":
            body: dict[str, Any] = {"iss": self.issuer, "aud": CLIENT_ID, "sub": sub, "iat": now, "exp": now + 300,
                                    "nonce": nonce, "auth_time": auth_time, **claims, **self.id_overrides}
        else:
            body = {"iss": self.issuer, "aud": AUDIENCE, "sub": sub, "iat": now, "exp": now + self.access_expires_in,
                    "jti": secrets.token_hex(8), "groups": self.groups.get(sub, []), **self.access_claims}
        header = {"alg": self.key.alg, "typ": "JWT", "kid": self.key.kid, **(self.id_header if kind == "id" else {})}
        return sign_token({k: v for k, v in header.items() if v is not None}, {k: v for k, v in body.items() if v is not None}, self.key)

    def token(self, form: dict[str, str], authorization: str | None) -> tuple[int, dict[str, Any]]:
        self.token_calls.append(dict(form))
        if not self._client_ok(form, authorization):
            return 401, {"error": "invalid_client"}
        with self._lock:
            if form.get("grant_type") == "authorization_code":
                grant = self._codes.pop(form.get("code", ""), None)
                challenge = b64url(hashlib.sha256(form.get("code_verifier", "").encode()).digest())
                if grant is None or grant["challenge"] != challenge or grant["redirect_uri"] != form.get("redirect_uri"):
                    return 400, {"error": "invalid_grant"}
            elif form.get("grant_type") == "refresh_token":
                if self.fail_refresh:
                    return 400, {"error": "invalid_grant"}
                grant = self._refresh.pop(form.get("refresh_token", ""), None) if self.rotate_refresh else self._refresh.get(form.get("refresh_token", ""))
                if grant is None:
                    return 400, {"error": "invalid_grant"}
            else:
                return 400, {"error": "unsupported_grant_type"}
            refresh = secrets.token_urlsafe(24)
            self._refresh[refresh] = grant
        response: dict[str, Any] = {
            "token_type": "Bearer", "expires_in": self.access_expires_in, "refresh_token": refresh,
            "access_token": self._mint("access", grant["sub"], None, grant["auth_time"], {}),
        }
        if form["grant_type"] == "authorization_code":
            response["id_token"] = self._mint("id", grant["sub"], grant["nonce"], grant["auth_time"], grant["claims"])
        response.update(self.token_overrides)
        return 200, {k: v for k, v in response.items() if v is not None}
