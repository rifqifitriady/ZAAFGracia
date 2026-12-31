"""`Snapshot.required_capabilities` derived from the document (C2 spec §7.4). The names match what
`gatewayd` lists in `/v1/status`; the node's own check stays the final authority, so a document of
an unexpected shape requires only `ALWAYS` and never raises. A revision with a staleness limit also
requires `managed_staleness` (C3 §8), so a node that would ignore the limit is shown incompatible
instead of being sent it."""

from __future__ import annotations

from typing import Any

from gateway_control.secret_refs import referenced_secret_ids

ALWAYS = ("routing", "managed")
# Every name this module can require. Each is one gatewayd lists (checked end to end, the whole list in
# tests/integration/test_distribution.py), `managed_staleness` (the node-side staleness limit, C3b) included.
# A node that does not list it is shown incompatible for a revision that carries a limit. `python_plugins`
# is listed by gatewayd since C4b, `response_cache` since E4a.
NAMES = (
    *ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins", "upstream_health",
    "client_ip", "ip_access", "cors", "route_filters", "managed_staleness", "python_plugins",
    "response_cache",  # Listed by every gatewayd since E4a.
    "secret_bundle",  # Listed by a managed gatewayd only; required when the document references a secret.
    "jwt_identity", "authorization",
    "client_auth", "client_cert",  # listed by every gatewayd that has the downstream client-certificate step.
    "credential_sets", "api_key",  # the credential channel, and the `api_key` policy kind
    "client_cert_sets",  # a `client_cert` policy that names a key set; listed by a managed gatewayd only.
    "jwt_profile",  # `token_profile` and `required_claims` of a `jwt` policy.
    "introspection",  # the `introspection` policy kind. Listed by a managed gatewayd only.
)

# The `jwt` policy fields a node without E2b1 rejects at parse time (it denies unknown fields).
JWT_IDENTITY_FIELDS = ("identity", "allow_any_authenticated", "forward_credential")
# The `jwt` policy fields a node without `jwt_profile` rejects at parse time. `jwt_identity` is not enough: a node
# that lists it but not `jwt_profile` still denies these two fields.
JWT_PROFILE_FIELDS = ("token_profile", "required_claims")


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
    # C4: Python entries and `plugin_servers` are fields an older node rejects at parse time, even an empty
    # list (as for `filters`), so a list is enough to require the name.
    if any(plugin.get("kind") == "python" for plugin in plugins) or isinstance(spec.get("plugin_servers"), list):
        required.append("python_plugins")
    # E4: `response_cache_store` and the `response_cache` policy kind are fields an older node rejects at
    # parse time, so either one requires the name.
    if isinstance(spec.get("response_cache_store"), dict) or "response_cache" in kinds:
        required.append("response_cache")
    # A document that references a secret needs the node to take a bundle.
    if referenced_secret_ids(document):
        required.append("secret_bundle")
    # E2b1: the identity fields of a `jwt` policy are unknown to an older node, which would NACK the document.
    # The rate-limit key `consumer` is a value an older node does not know either.
    if any(
        (policy.get("kind") == "jwt" and any(field in policy for field in JWT_IDENTITY_FIELDS))
        or (policy.get("kind") == "local_rate_limit" and policy.get("key") == "consumer")
        for policy in _objects(spec.get("policies"))
    ):
        required.append("jwt_identity")
    # E2b1: the `authorization` kind is unknown to an older node, which would NACK the document.
    if "authorization" in kinds:
        required.append("authorization")
    # The listener block `client_auth` and the `client_cert` policy kind are unknown to an older node,
    # which would NACK the document at parse time. A `client_auth` on a listener the node does not serve
    # over TLS is still the field an older node rejects, so the field alone requires the name.
    if any(isinstance(listener.get("client_auth"), dict) for listener in _objects(spec.get("listeners"))):
        required.append("client_auth")
    if "client_cert" in kinds:
        required.append("client_cert")
    # A declared key set needs the channel that carries it, and an `api_key` policy the node-side verifier; an older
    # node would NACK either at parse time (it denies unknown fields and kinds).
    if isinstance(spec.get("credential_sets"), list):
        required.append("credential_sets")
    if "api_key" in kinds:
        required.append("api_key")
    # A `client_cert` policy with `credential_set` reads a key set of certificates: the field is unknown to a node
    # without the dynamic form, and the set needs the channel, which `credential_sets` already requires.
    # A declared set of that kind is offered to a node only when it can hold it, so the declaration alone requires the
    # name even while no policy binds the set yet.
    if any(
        policy.get("kind") == "client_cert" and "credential_set" in policy for policy in _objects(spec.get("policies"))
    ) or any(declared.get("kind") == "client_cert" for declared in _objects(spec.get("credential_sets"))):
        required.append("client_cert_sets")
    # Two more `jwt` fields, and the `introspection` kind, are unknown to an older node, which would NACK the document.
    if any(policy.get("kind") == "jwt" and any(field in policy for field in JWT_PROFILE_FIELDS) for policy in _objects(spec.get("policies"))):
        required.append("jwt_profile")
    if "introspection" in kinds:
        required.append("introspection")
    # The names come back in `NAMES` order, whatever the order of the checks above.
    return [name for name in NAMES if name in required]
