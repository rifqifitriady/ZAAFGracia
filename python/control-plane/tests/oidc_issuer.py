"""A fake OIDC issuer for the tests: discovery and JWKS over HTTPS on 127.0.0.1, plus token minting.

The pattern of `tests/integration/jwks_server.py` (V4), extended with discovery, an ES256 key and
hand-built tokens (so tests can mint `alg: none`, HS256 and other tokens no library would sign).
Keys and certificates are generated at test time; nothing is committed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import ssl
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from pki import TestCa

AUDIENCE = "gateway-control"
DISCOVERY_PATH = "/.well-known/openid-configuration"
JWKS_PATH = "/jwks"
REDIRECT_PATH = "/redirect"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _uint(value: int, length: int | None = None) -> str:
    return b64url(value.to_bytes(length or (value.bit_length() + 7) // 8, "big"))


class SigningKey:
    """An RS256 (RSA 2048) or ES256 (P-256) key with a `kid`."""

    def __init__(self, kid: str, alg: str = "RS256", *, rsa_bits: int = 2048) -> None:
        self.kid = kid
        self.alg = alg
        if alg == "RS256":
            self.private = rsa.generate_private_key(public_exponent=65537, key_size=rsa_bits)
        else:
            self.private = ec.generate_private_key(ec.SECP256R1())

    def jwk(self) -> dict[str, Any]:
        numbers = self.private.public_key().public_numbers()
        if self.alg == "RS256":
            return {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": self.kid, "n": _uint(numbers.n), "e": _uint(numbers.e)}
        return {"kty": "EC", "use": "sig", "alg": "ES256", "kid": self.kid, "crv": "P-256",
                "x": _uint(numbers.x, 32), "y": _uint(numbers.y, 32)}

    def public_pem(self) -> bytes:
        return self.private.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )

    def sign(self, signing_input: bytes) -> bytes:
        if self.alg == "RS256":
            return self.private.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        r, s = decode_dss_signature(self.private.sign(signing_input, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


class FakeIssuer:
    """Serves discovery at DISCOVERY_PATH and JWKS at JWKS_PATH on https://127.0.0.1:<port>.

    Binds port 0 itself. `keys` can be replaced while running; `discovery` overrides discovery
    fields; `raw[path]` serves exact bytes; `delay` slows every answer; `available = False` answers
    503; `fetches` counts requests by path."""

    def __init__(self, ca: TestCa, keys: list[SigningKey]) -> None:
        self.keys = keys
        self.discovery: dict[str, Any] = {}
        self.available = True
        self.raw: dict[str, bytes] = {}  # path -> body served verbatim (200), overrides discovery/JWKS
        self.delay = 0.0  # seconds to wait before answering
        self.fetches: Counter[str] = Counter()
        issuer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                issuer.fetches[self.path] += 1
                if issuer.delay:
                    time.sleep(issuer.delay)
                if not issuer.available:
                    status, body = 503, b"{}"
                elif self.path in issuer.raw:
                    status, body = 200, issuer.raw[self.path]
                elif self.path == DISCOVERY_PATH:
                    status, body = 200, json.dumps(
                        {"issuer": issuer.issuer, "jwks_uri": issuer.issuer + JWKS_PATH, **issuer.discovery}
                    ).encode()
                elif self.path == REDIRECT_PATH:
                    status, body = 302, b"{}"
                elif self.path == JWKS_PATH:
                    status, body = 200, json.dumps({"keys": [k.jwk() for k in issuer.keys]}).encode()
                else:
                    status, body = 404, b"{}"
                self.send_response(status)
                self.send_header("content-type", "application/json")
                if status == 302:
                    self.send_header("location", DISCOVERY_PATH)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        issued = ca.issue("oidc-issuer", ["127.0.0.1"])
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(issued.cert_file, issued.key_file)
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.httpd.daemon_threads = True
        self.issuer = f"https://127.0.0.1:{self.httpd.server_address[1]}"
        self.ca_file = ca.ca_file
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    @property
    def jwks_fetches(self) -> int:
        return self.fetches[JWKS_PATH]

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def token(
        self,
        key: SigningKey,
        sub: str | None = "alice",
        *,
        groups: list[str] | None = None,
        header: dict[str, Any] | None = None,
        **claims: Any,
    ) -> str:
        """A signed token. A claim or header value of None removes that member."""
        now = int(time.time())
        body: dict[str, Any] = {"iss": self.issuer, "aud": AUDIENCE, "sub": sub, "iat": now, "exp": now + 300}
        if groups is not None:
            body["groups"] = groups
        body.update(claims)
        head: dict[str, Any] = {"alg": key.alg, "typ": "JWT", "kid": key.kid, **(header or {})}
        return sign_token({k: v for k, v in head.items() if v is not None}, {k: v for k, v in body.items() if v is not None}, key)


def sign_token(header: dict[str, Any], claims: dict[str, Any], key: SigningKey) -> str:
    """Signs with `key` according to header["alg"]: RS256/ES256 with the key, HS256 with the key's
    public PEM bytes as the HMAC secret (the classic confusion attack), `none` with no signature."""
    signing_input = f"{b64url(json.dumps(header).encode())}.{b64url(json.dumps(claims).encode())}".encode()
    alg = header.get("alg")
    if alg == "none":
        signature = b""
    elif alg == "HS256":
        signature = hmac.new(key.public_pem(), signing_input, hashlib.sha256).digest()
    else:
        signature = key.sign(signing_input)
    return f"{signing_input.decode()}.{b64url(signature)}"
