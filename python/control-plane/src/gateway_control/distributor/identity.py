"""The peer's identity from its client certificate (C2 spec §3.2, §7.2). The TLS layer has already
checked the chain against `client_ca_file` and the validity window.

The rule is gatewayd's `node_id_of` (crates/gateway-distribution/src/identity.rs): every URI SAN
whose scheme is `zaaf`, in any case, is a candidate and other SANs are ignored; there must be exactly
one candidate; it must read `zaaf://node/<node-id>` with the scheme and the host `node` compared
case-insensitively (ASCII only) and the id compared exactly, so no case folding or percent-decoding
ever changes an id. `ZAAF://NODE/edge-1` is `edge-1`; `zaaf://node/Edge-1`, `zaaf://node/x/` and a
second `zaaf:` URI of any shape make the identity invalid.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from cryptography import x509

NODE_URI_PREFIX = "zaaf://node/"
NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
TLS_VERSION_KEY = "ssl_tls_version"  # grpcio's auth-context property for the negotiated version (spike S3)
REQUIRED_TLS_VERSION = "TLSv1.3"  # decision D-D: a stream that carries secrets runs at 1.3


class IdentityInvalid(Exception):
    """No single valid `zaaf://node/` URI SAN."""


@dataclass(frozen=True)
class PeerIdentity:
    node_id: str
    serial: str  # lower-case hex, no leading zeros (as gatewayd reports it)
    not_after: datetime  # UTC
    tls_version: str | None = None  # as grpcio reports it (`TLSv1.3`); None when the context did not say


def _is_zaaf(uri: str) -> bool:
    scheme, colon, _ = uri.partition(":")
    return bool(colon) and scheme.isascii() and scheme.lower() == "zaaf"


def node_id_of(uris: Sequence[str]) -> str | None:
    candidates = [uri for uri in uris if _is_zaaf(uri)]
    if len(candidates) != 1:
        return None
    uri = candidates[0]
    prefix = uri[: len(NODE_URI_PREFIX)]
    if not (prefix.isascii() and prefix.lower() == NODE_URI_PREFIX):
        return None
    node_id = uri[len(NODE_URI_PREFIX) :]
    return node_id if NODE_ID_RE.fullmatch(node_id) else None


def _tls_version(auth_context: Mapping[str, Sequence[bytes]]) -> str | None:
    values = auth_context.get(TLS_VERSION_KEY) or []
    if len(values) != 1:
        return None
    try:
        return bytes(values[0]).decode("ascii")
    except UnicodeDecodeError:
        return None


def peer_identity(auth_context: Mapping[str, Sequence[bytes]]) -> PeerIdentity:
    """Parses `x509_pem_cert` from the grpc auth context."""
    pems = auth_context.get("x509_pem_cert") or []
    if len(pems) != 1:
        raise IdentityInvalid()
    try:
        cert = x509.load_pem_x509_certificate(pems[0])
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        uris = names.get_values_for_type(x509.UniformResourceIdentifier)
    except (ValueError, x509.ExtensionNotFound, x509.DuplicateExtension, x509.UnsupportedGeneralNameType):
        raise IdentityInvalid() from None
    node_id = node_id_of(uris)
    if node_id is None:
        raise IdentityInvalid()
    return PeerIdentity(node_id, format(cert.serial_number, "x"), cert.not_valid_after_utc, _tls_version(auth_context))
