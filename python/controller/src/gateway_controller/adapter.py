"""The configuration adapter (K1 design 10): a Gateway, the set's mapping and the Secrets it may use become
one native document, byte for byte the same on every run.

K1 emits the native `gateway.example.org/v1alpha1` document with listeners only: `routes` and
`backends` are empty (the node accepts that for the Kubernetes source only, design 10.3). The result
is a pure function of its inputs: no clock, no random order, no resource version.

Problems are collected, never raised: a listener that cannot be served gets one of the fixed codes
below, and the Gateway is `Accepted=False` with the first few of them named in the message. The
message names a listener and a code, never a value from the Gateway or a Secret.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from gateway_controller.settings import DNS_LABEL_RE, MAX_LISTENERS_PER_SET, SetConfig, Settings

API_VERSION = "gateway.example.org/v1alpha1"
KIND = "GatewayConfig"
NATIVE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
MAX_DOCUMENT_BYTES = 4_194_304  # the node's cap (envelope.rs MAX_PAYLOAD_BYTES)
MAX_NAMED_PROBLEMS = 5  # listeners named in one status message

# Gateway-level reasons of `Accepted=False`: all three are reasons the Gateway API itself defines; the detail
# (which field, which listener) goes into the condition message.
REASON_LISTENERS_NOT_VALID = "ListenersNotValid"
REASON_UNSUPPORTED_ADDRESS = "UnsupportedAddress"
REASON_UNSUPPORTED_FIELD = "InvalidParameters"

# Listener problem codes (design 10.1). The first five are the design's; the rest name the other ways a
# listener is not served in K1.
CERTIFICATE_REF_UNSUPPORTED = "certificate_ref_unsupported"
CERTIFICATE_REF_NOT_PERMITTED = "certificate_ref_not_permitted"
CERTIFICATE_INVALID = "certificate_invalid"
SECRET_FORBIDDEN = "secret_forbidden"
LISTENER_CONFLICT = "listener_conflict"
LISTENER_UNMAPPED = "listener_unmapped"
LISTENER_NAME_INVALID = "listener_name_invalid"
LISTENER_PROTOCOL_UNSUPPORTED = "listener_protocol_unsupported"
TOO_MANY_LISTENERS = "too_many_listeners"
ADDRESSES_UNSUPPORTED = "addresses_unsupported"  # Gateway level: `spec.addresses` is set
FIELD_UNSUPPORTED = "field_unsupported"  # Gateway level: a field the source does not carry
LISTENER_CODES = (
    CERTIFICATE_REF_UNSUPPORTED,
    CERTIFICATE_REF_NOT_PERMITTED,
    CERTIFICATE_INVALID,
    SECRET_FORBIDDEN,
    LISTENER_CONFLICT,
    LISTENER_UNMAPPED,
    LISTENER_NAME_INVALID,
    LISTENER_PROTOCOL_UNSUPPORTED,
    TOO_MANY_LISTENERS,
)

ALWAYS = ("routing", "managed")


@dataclass(frozen=True)
class SecretRefs:
    """The two bundle entries of a usable Secret, which the document refers to by id (design 10.6)."""

    certificate: str
    key: str


# What the TLS Secret reader knows about a name in `tls_secrets`: its ids, or the fixed code it failed with.
SecretState = SecretRefs | Literal["certificate_invalid", "secret_forbidden"]
# The only codes a Secret may fail with; any other text from a reader is never repeated in a message.
SECRET_CODES = (CERTIFICATE_INVALID, SECRET_FORBIDDEN)


@dataclass(frozen=True)
class Problem:
    listener: str  # the Gateway listener name, or "" for the Gateway itself
    code: str


@dataclass(frozen=True)
class Adapted:
    """The outcome of one adaptation. `document` is None when anything is wrong: then `problems` says what."""

    document: dict[str, Any] | None
    content: bytes
    sha256: str
    required: tuple[str, ...]
    secret_names: tuple[str, ...]  # the Secrets the document refers to, sorted
    reason: str | None
    problems: tuple[Problem, ...]

    @property
    def accepted(self) -> bool:
        return self.document is not None

    def message(self) -> str:
        """A status message that names listeners and codes only."""
        named = [f"listener {_safe(p.listener)}: {p.code}" if p.listener else p.code for p in self.problems[:MAX_NAMED_PROBLEMS]]
        extra = len(self.problems) - len(named)
        return "; ".join(named) + (f"; and {extra} more" if extra > 0 else "")


def _safe(name: str) -> str:
    """A listener name as it may appear in a message: an API server validates it, but a status text is
    only ever built from text that matches the label form."""
    return name if DNS_LABEL_RE.fullmatch(name) else "?"


def native_listener_id(name: str) -> str | None:
    """Design 10.2: the Gateway listener name if it fits the native pattern, else `l-` plus the name if that
    fits, else None. (Gateway listener names are RFC 1123 labels and may start with a digit.)"""
    if NATIVE_ID_RE.fullmatch(name):
        return name
    padded = f"l-{name}"
    return padded if DNS_LABEL_RE.fullmatch(name) and NATIVE_ID_RE.fullmatch(padded) else None


def secret_base(namespace: str, name: str) -> str:
    """`s-` plus 24 hex characters of the SHA-256 of `namespace/name` (design 10.6)."""
    return "s-" + hashlib.sha256(f"{namespace}/{name}".encode()).hexdigest()[:24]


def canonical(document: Mapping[str, Any]) -> bytes:
    """Sorted keys, no whitespace, no ASCII escaping (design 10.4)."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


# A fixed document of the adapter's shape (one HTTP listener, empty tables), checked by the self-check while the
# check program looks broken: any verdict on it shows that the program and its temp directory work again.
SELF_CHECK_DOCUMENT = canonical(
    {
        "apiVersion": API_VERSION,
        "kind": KIND,
        "metadata": {"name": "self-check"},
        "spec": {
            "listeners": [{"id": "http", "address": "127.0.0.1:8080", "protocol": "HTTP", "http2": False}],
            "admin": {"socket_path": "/run/gateway/admin.sock"},
            "telemetry": {"metrics_address": "127.0.0.1:9090", "log_level": "info"},
            "limits": {"max_in_flight": 1024, "max_header_bytes": 32768, "max_body_bytes": 16777216},
            "timeouts": {"connect_ms": 1000, "upstream_header_ms": 5000, "idle_ms": 60000, "total_ms": 0},
            "backends": [],
            "routes": [],
            "policies": [],
            "plugins": [],
        },
    }
)


def document_name(set_id: UUID) -> str:
    return f"k8s-{set_id.hex[:12]}"


def required_capabilities(document: Mapping[str, Any], *, lease: bool = True) -> tuple[str, ...]:
    """Design 10.5, by the rules of the control plane's `capabilities.py`: always `routing` and `managed`,
    `https_listeners` when a listener is HTTPS, `managed_staleness` when the lease is not 0, `secret_bundle`
    when a listener refers to a secret, and `kubernetes_source`."""
    listeners = document.get("spec", {}).get("listeners", [])
    required = list(ALWAYS)
    if any(listener.get("protocol") == "HTTPS" for listener in listeners):
        required.append("https_listeners")
    if lease:
        required.append("managed_staleness")
    if any("tls" in listener for listener in listeners):
        required.append("secret_bundle")
    required.append("kubernetes_source")
    return tuple(required)


def adapt(settings: Settings, entry: SetConfig, set_id: UUID, gateway: Mapping[str, Any], secrets: Mapping[str, SecretState]) -> Adapted:
    """Builds the document for one Gateway. `gateway` is the informer's trimmed object; `secrets` has one
    state for each name in `entry.tls_secrets` that the reader has looked at."""
    spec = gateway.get("spec", {})
    namespace = gateway.get("metadata", {}).get("namespace", "")
    problems: list[Problem] = []
    reason = REASON_LISTENERS_NOT_VALID
    if spec.get("addresses"):
        return _refused(REASON_UNSUPPORTED_ADDRESS, [Problem("", ADDRESSES_UNSUPPORTED)])
    if spec.get("extra_fields"):
        return _refused(REASON_UNSUPPORTED_FIELD, [Problem("", FIELD_UNSUPPORTED)])
    gateway_listeners = spec.get("listeners", [])
    if spec.get("listener_count", len(gateway_listeners)) > MAX_LISTENERS_PER_SET or not gateway_listeners:
        return _refused(REASON_LISTENERS_NOT_VALID, [Problem("", TOO_MANY_LISTENERS if gateway_listeners else LISTENER_UNMAPPED)])

    mapping = {m.gateway_listener: m for m in entry.listeners}
    native: dict[str, dict[str, Any]] = {}
    used: set[str] = set()
    for item in gateway_listeners:
        name = str(item.get("name", ""))
        found = _listener(item, name, namespace, entry, mapping, secrets, used)
        if isinstance(found, str):
            problems.append(Problem(name, found))
            continue
        listener, secret = found
        if listener["id"] in native:
            problems.append(Problem(name, LISTENER_CONFLICT))
            continue
        native[listener["id"]] = listener
        if secret is not None:
            used.add(secret)
    if problems:
        return _refused(reason, problems)

    d = settings.defaults
    document: dict[str, Any] = {
        "apiVersion": API_VERSION,
        "kind": KIND,
        "metadata": {"name": document_name(set_id)},
        "spec": {
            "listeners": [native[key] for key in sorted(native)],
            "admin": {"socket_path": d.admin_socket_path},
            "telemetry": {"metrics_address": d.metrics_address, "log_level": "info"},
            "limits": {"max_in_flight": d.max_in_flight, "max_header_bytes": d.max_header_bytes, "max_body_bytes": d.max_body_bytes},
            "timeouts": {"connect_ms": d.connect_ms, "upstream_header_ms": d.upstream_header_ms, "idle_ms": d.idle_ms, "total_ms": d.total_ms},
            "backends": [],
            "routes": [],
            "policies": [],
            "plugins": [],
        },
    }
    content = canonical(document)
    if len(content) > MAX_DOCUMENT_BYTES:
        return _refused(REASON_LISTENERS_NOT_VALID, [Problem("", TOO_MANY_LISTENERS)])
    return Adapted(
        document=document,
        content=content,
        sha256=hashlib.sha256(content).hexdigest(),
        required=required_capabilities(document),
        secret_names=tuple(sorted(used)),
        reason=None,
        problems=(),
    )


def _refused(reason: str, problems: list[Problem]) -> Adapted:
    return Adapted(None, b"", "", (), (), reason, tuple(problems))


def _listener(
    item: Mapping[str, Any],
    name: str,
    namespace: str,
    entry: SetConfig,
    mapping: Mapping[str, Any],
    secrets: Mapping[str, SecretState],
    used: set[str],
) -> tuple[dict[str, Any], str | None] | str:
    """One native listener and the Secret it uses, or the code it fails with."""
    native_id = native_listener_id(name)
    if native_id is None:
        return LISTENER_NAME_INVALID
    mapped = mapping.get(name)
    if mapped is None:
        return LISTENER_UNMAPPED
    protocol = item.get("protocol")
    tls = item.get("tls")
    if protocol == "HTTP":
        if tls is not None:
            return CERTIFICATE_REF_UNSUPPORTED
        return {"id": native_id, "address": mapped.address, "protocol": "HTTP", "http2": mapped.http2}, None
    if protocol != "HTTPS":
        return LISTENER_PROTOCOL_UNSUPPORTED
    if not isinstance(tls, Mapping):
        return CERTIFICATE_REF_UNSUPPORTED
    refs = tls.get("certificateRefs", [])
    if tls.get("mode") not in ("", "Terminate") or tls.get("options") or tls.get("extra_fields") or len(refs) != 1:
        return CERTIFICATE_REF_UNSUPPORTED
    ref = refs[0]
    if ref.get("group", "") != "" or ref.get("kind", "Secret") != "Secret" or not ref.get("name"):
        return CERTIFICATE_REF_UNSUPPORTED
    if ref.get("namespace", namespace) != namespace:
        return CERTIFICATE_REF_NOT_PERMITTED
    secret = str(ref["name"])
    if secret not in entry.tls_secrets:
        return SECRET_FORBIDDEN
    state = secrets.get(secret)
    if state is None:
        return CERTIFICATE_INVALID
    if isinstance(state, str):
        return state if state in SECRET_CODES else CERTIFICATE_INVALID
    return {
        "id": native_id,
        "address": mapped.address,
        "protocol": "HTTPS",
        "http2": mapped.http2,
        "tls": {"certificate_ref": state.certificate, "private_key_ref": state.key},
    }, secret
