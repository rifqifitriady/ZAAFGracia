"""`ADMIN_AUDIENCE_REUSE` (E2 spec 6.1): an API policy must not accept the tokens the control plane's own
admin sign-in accepts. The control plane refuses a publish in which a `jwt` or `introspection` policy has
the same `issuer` and `audience` as its own `oidc` settings. It cannot prevent every misuse (an identity
provider may issue one audience to both), but it removes the configuration where an admin token is
accepted by an API route. Never raises: a document of an unexpected shape has no such policy."""

from __future__ import annotations

from typing import Any

from gateway_control.settings import OidcSettings

CODE = "ADMIN_AUDIENCE_REUSE"
POLICY_KINDS = ("jwt", "introspection")


def reuse_errors(document: Any, oidc: OidcSettings) -> list[dict[str, str]]:
    """One error per offending policy, with the pointer of the policy, in document order."""
    spec = document.get("spec") if isinstance(document, dict) else None
    policies = spec.get("policies") if isinstance(spec, dict) else None
    if not isinstance(policies, list):
        return []
    return [
        {
            "code": CODE,
            "pointer": f"/spec/policies/{index}",
            "message": "this policy accepts the issuer and audience of the control plane's own sign-in; "
            "use the API's own audience so that an admin token is not accepted by an API route",
        }
        for index, policy in enumerate(policies)
        if isinstance(policy, dict)
        and policy.get("kind") in POLICY_KINDS
        and policy.get("issuer") == oidc.issuer
        and policy.get("audience") == oidc.audience
    ]
