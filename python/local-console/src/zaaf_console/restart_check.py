"""Advisory copy of gatewayd's restart-required rules (V6 `restart_required`). The gateway stays the
authority: a 409 RESTART_REQUIRED from the reload is the backstop when these rules drift from Rust."""

from __future__ import annotations

import ipaddress
from typing import Any

RESTART_REQUIRED = "RESTART_REQUIRED"


def _get(document: Any, *keys: str) -> Any:
    value: Any = document
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _listeners(document: dict[str, Any]) -> list[Any]:
    listeners = _get(document, "spec", "listeners")
    return listeners if isinstance(listeners, list) else []


def _address_key(address: Any) -> Any:
    """gatewayd compares parsed `SocketAddr`s, so `[::1]:80` and `[0:0:0:0:0:0:0:1]:80` are one address.
    Text that does not parse is compared as text (the Rust compiler would have rejected it anyway)."""
    if not isinstance(address, str):
        return address
    host, separator, port = address.rpartition(":")
    if not separator or not port.isascii() or not port.isdigit():
        return address
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
        try:
            return (ipaddress.IPv6Address(host), int(port))
        except ValueError:
            return address
    try:
        return (ipaddress.IPv4Address(host), int(port))
    except ValueError:
        return address


def _listener_tls(listener: dict[str, Any]) -> tuple[Any, Any] | None:
    # The compiled listener carries the tls block only for HTTPS, and `None` when an HTTPS listener has none.
    if listener.get("protocol") != "HTTPS":
        return None
    tls = listener.get("tls")
    if not isinstance(tls, dict):
        return None
    return (tls.get("certificate_file"), tls.get("private_key_file"))


def restart_required(active: dict[str, Any], candidate: dict[str, Any]) -> list[dict[str, str]]:
    problems: list[dict[str, str]] = []

    def push(pointer: str, what: str) -> None:
        problems.append({"code": RESTART_REQUIRED, "pointer": pointer, "message": f"changing {what} requires a restart"})

    old = _listeners(active)
    new = _listeners(candidate)
    if len(old) != len(new):
        push("/spec/listeners", "the number of listeners")
    else:
        for i, (a, b) in enumerate(zip(old, new)):
            a = a if isinstance(a, dict) else {}
            b = b if isinstance(b, dict) else {}
            if a.get("id") != b.get("id"):
                push(f"/spec/listeners/{i}/id", "a listener id")
            if _address_key(a.get("address")) != _address_key(b.get("address")):
                push(f"/spec/listeners/{i}/address", "a listener address")
            if a.get("protocol") != b.get("protocol"):
                push(f"/spec/listeners/{i}/protocol", "a listener protocol")
            if bool(a.get("http2", False)) != bool(b.get("http2", False)):
                push(f"/spec/listeners/{i}/http2", "a listener's http2 setting")
            if _listener_tls(a) != _listener_tls(b):
                push(f"/spec/listeners/{i}/tls", "a listener's certificate or key path")
    if _get(active, "spec", "admin", "socket_path") != _get(candidate, "spec", "admin", "socket_path"):
        push("/spec/admin/socket_path", "the admin socket path")
    if _get(active, "spec", "telemetry", "metrics_address") != _get(candidate, "spec", "telemetry", "metrics_address"):
        push("/spec/telemetry/metrics_address", "the metrics address")
    return problems
