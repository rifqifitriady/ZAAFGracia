"""`Snapshot.required_capabilities` derived from the document (C2 spec §7.4). The names match what
`gatewayd` lists in `/v1/status`; the node's own check stays the final authority, so a document of
an unexpected shape requires only `ALWAYS` and never raises."""

from __future__ import annotations

from typing import Any

ALWAYS = ("routing", "managed")
# Every name this module can require; each must be one gatewayd lists (checked end to end).
NAMES = (*ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins", "upstream_health", "client_ip", "ip_access", "cors", "route_filters")


def _objects(value: Any) -> list[dict[str, Any]]:
    """The objects of a JSON array; anything else has none."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def required_capabilities(document: Any) -> list[str]:
    spec = document.get("spec") if isinstance(document, dict) else None
    if not isinstance(spec, dict):
        spec = {}
    kinds = {policy.get("kind") for policy in _objects(spec.get("policies")) if isinstance(policy.get("kind"), str)}
    required = list(ALWAYS)
    if any(listener.get("protocol") == "HTTPS" for listener in _objects(spec.get("listeners"))):
        required.append("https_listeners")
    if any(isinstance(b.get("tls"), dict) and b["tls"].get("enabled") is True for b in _objects(spec.get("backends"))):
        required.append("upstream_tls")
    if "jwt" in kinds:
        required.append("jwt")
    if "local_rate_limit" in kinds:
        required.append("local_rate_limit")
    if isinstance(spec.get("plugins"), list) and spec["plugins"]:
        required.append("lua_plugins")
    # A node without E3 does not know the field: shown as incompatible rather than NACKed.
    if any(isinstance(b.get("health"), dict) for b in _objects(spec.get("backends"))):
        required.append("upstream_health")
    # E1a fields: a node without them would NACK the document at parse time, so it is shown incompatible.
    if any(isinstance(listener.get("client_ip"), dict) for listener in _objects(spec.get("listeners"))):
        required.append("client_ip")
    if "ip_access" in kinds:
        required.append("ip_access")
    if "cors" in kinds:
        required.append("cors")
    # E1b: a node without route filters rejects the `filters` key as unknown, even an empty list.
    if any(isinstance(route.get("filters"), list) for route in _objects(spec.get("routes"))):
        required.append("route_filters")
    return required
