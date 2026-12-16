"""`Snapshot.required_capabilities` derived from the document (C2 spec §7.4). The names match what
`gatewayd` lists in `/v1/status`; the node's own check stays the final authority, so a document of
an unexpected shape requires only `ALWAYS` and never raises. A revision with a staleness limit also
requires `managed_staleness` (C3 §8), so a node that would ignore the limit is shown incompatible
instead of being sent it."""

from __future__ import annotations

from typing import Any

ALWAYS = ("routing", "managed")
# Every name this module can require. Each is one gatewayd lists (checked end to end, the whole list in
# tests/integration/test_distribution.py), `managed_staleness` (the node-side staleness limit, C3b) included.
# A node that does not list it is shown incompatible for a revision that carries a limit. `python_plugins`
# is not listed by gatewayd until C4b (test_distribution.py subtracts it until then).
NAMES = (
    *ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins", "upstream_health",
    "client_ip", "ip_access", "cors", "route_filters", "managed_staleness", "python_plugins",
)


def _objects(value: Any) -> list[dict[str, Any]]:
    """The objects of a JSON array; anything else has none."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def required_capabilities(document: Any, *, max_stale_seconds: int | None = None) -> list[str]:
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
    # C4a: an entry is Python only with `kind: "python"`; any other object is Lua, as before the field existed.
    plugins = _objects(spec.get("plugins"))
    if any(plugin.get("kind") != "python" for plugin in plugins):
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
    if max_stale_seconds:
        required.append("managed_staleness")
    # C4a: Python entries and `plugin_servers` are fields an older node rejects at parse time. The name
    # is listed by gatewayd from C4b on; until then every node is shown incompatible with such a document.
    # Each branch that merges after another re-appends its name at the end of NAMES, so this stays last.
    if any(plugin.get("kind") == "python" for plugin in plugins) or _objects(spec.get("plugin_servers")):
        required.append("python_plugins")
    return required
