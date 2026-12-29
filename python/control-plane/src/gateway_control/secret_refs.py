"""The secret ids a configuration document references (E2 spec 9.1). One place decides what counts as a
reference, so the capability list, the publish pins and the distributor's bundle all agree. Never raises: a
document of an unexpected shape references nothing (the node's own check stays the final authority)."""

from __future__ import annotations

from typing import Any


# The kind of secret each reference field must name.
REFERENCE_KINDS = {"certificate_ref": "tls_certificate", "private_key_ref": "tls_private_key", "ca_ref": "ca_bundle"}


def references(document: Any) -> list[tuple[str, str]]:
    """`(secret id, JSON pointer of the reference)` in document order: `tls.certificate_ref` and
    `tls.private_key_ref` of each HTTPS listener, then its `client_auth.ca_ref` (E2d). The node keeps `tls`
    and `client_auth` for HTTPS listeners only, so a reference on an HTTP listener is not one."""
    spec = document.get("spec") if isinstance(document, dict) else None
    listeners = spec.get("listeners") if isinstance(spec, dict) else None
    found: list[tuple[str, str]] = []
    if isinstance(listeners, list):
        for index, listener in enumerate(listeners):
            if not isinstance(listener, dict) or listener.get("protocol") != "HTTPS":
                continue
            for block, keys in (("tls", ("certificate_ref", "private_key_ref")), ("client_auth", ("ca_ref",))):
                fields = listener.get(block)
                if not isinstance(fields, dict):
                    continue
                for key in keys:
                    value = fields.get(key)
                    if isinstance(value, str):
                        found.append((value, f"/spec/listeners/{index}/{block}/{key}"))
    return found


def referenced_secret_ids(document: Any) -> list[str]:
    """Sorted, unique ids named by `references(document)`."""
    return sorted({secret_id for secret_id, _ in references(document)})


def reference_kind(pointer: str) -> str:
    """The kind of secret the reference at `pointer` (as `references` returns it) must name."""
    return REFERENCE_KINDS[pointer.rsplit("/", 1)[-1]]
