"""What an informer keeps of an object (K1 design section 9.2).

Only what reconcile reads, never the raw object. A trim function returns the kept dictionary, or None
for an object that is not ours (another controller's class, a Gateway of another class): the informer
counts it and drops it, so a foreign object never occupies a store slot. `managedFields`, other
annotations and labels, and any status that is not ours are dropped here.

The design's field list for a Gateway (9.2) omits what section 10.1 reads from a listener (`tls`) and
what it rejects (`spec` fields it does not support), so K1b also keeps `tls` (mode, references,
whether options are set) and `spec.extra_fields`, which holds the names (never the values) of the spec
fields beyond `gatewayClassName`, `listeners` and `addresses`. The presence of `allowedRoutes` is not kept.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

INSTALLATION_ANNOTATION = "gateway.example.org/installation"
MAX_LISTENERS_KEPT = 65  # one more than the 64 allowed, so reconcile can see the excess
OUR_CONDITIONS = ("Accepted", "Programmed")
Trim = Callable[[dict[str, Any]], dict[str, Any] | None]


def _meta(obj: dict[str, Any]) -> dict[str, Any]:
    meta = obj.get("metadata")
    return meta if isinstance(meta, dict) else {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def class_trim(controller_name: str) -> Trim:
    def trim(obj: dict[str, Any]) -> dict[str, Any] | None:
        spec = obj.get("spec") if isinstance(obj.get("spec"), dict) else {}
        if spec.get("controllerName") != controller_name:
            return None
        meta = _meta(obj)
        annotations = meta.get("annotations") if isinstance(meta.get("annotations"), dict) else {}
        kept: dict[str, Any] = {"name": _text(meta.get("name")), "generation": meta.get("generation", 0)}
        if INSTALLATION_ANNOTATION in annotations:
            kept["installation"] = _text(annotations[INSTALLATION_ANNOTATION])
        return {"metadata": kept, "spec": {"controllerName": controller_name, "parametersRef": isinstance(spec.get("parametersRef"), dict)}}

    return trim


def _listener(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    tls = raw.get("tls")
    kept: dict[str, Any] = {"name": _text(raw.get("name")), "port": raw.get("port"), "protocol": _text(raw.get("protocol"))}
    if "hostname" in raw:
        kept["hostname"] = _text(raw.get("hostname"))
    if isinstance(tls, dict):
        refs = tls.get("certificateRefs") if isinstance(tls.get("certificateRefs"), list) else []
        kept["tls"] = {
            "mode": _text(tls.get("mode")),
            "certificateRefs": [
                {key: _text(ref.get(key)) for key in ("group", "kind", "name", "namespace") if key in ref} for ref in refs[:4] if isinstance(ref, dict)
            ],
            "options": bool(tls.get("options")),
            "extra_fields": sorted(set(tls) - {"mode", "certificateRefs", "options"}),
        }
    return kept


def gateway_trim(own_classes: Callable[[], frozenset[str]]) -> Trim:
    """`own_classes()` is the names of the GatewayClasses that name our controller."""

    def trim(obj: dict[str, Any]) -> dict[str, Any] | None:
        spec = obj.get("spec") if isinstance(obj.get("spec"), dict) else {}
        class_name = _text(spec.get("gatewayClassName"))
        if class_name not in own_classes():
            return None
        meta = _meta(obj)
        listeners = spec.get("listeners") if isinstance(spec.get("listeners"), list) else []
        status = obj.get("status") if isinstance(obj.get("status"), dict) else {}
        conditions = status.get("conditions") if isinstance(status.get("conditions"), list) else []
        kept_meta = {key: meta[key] for key in ("namespace", "name", "uid", "generation", "resourceVersion", "deletionTimestamp", "creationTimestamp") if key in meta}
        return {
            "metadata": kept_meta,
            "spec": {
                "gatewayClassName": class_name,
                "listeners": [_listener(item) for item in listeners[:MAX_LISTENERS_KEPT]],
                "listener_count": len(listeners),
                "addresses": bool(spec.get("addresses")),
                "extra_fields": sorted(set(spec) - {"gatewayClassName", "listeners", "addresses"}),
            },
            "status": {
                "conditions": [
                    {key: cond[key] for key in ("type", "status", "reason", "message", "observedGeneration") if key in cond}
                    for cond in conditions
                    if isinstance(cond, dict) and cond.get("type") in OUR_CONDITIONS
                ]
            },
        }

    return trim


def pod_trim(obj: dict[str, Any]) -> dict[str, Any] | None:
    meta = _meta(obj)
    labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
    kept = {key: meta[key] for key in ("namespace", "name", "uid", "deletionTimestamp", "creationTimestamp") if key in meta}
    kept["labels"] = {str(k): _text(v) for k, v in labels.items()}
    return {"metadata": kept}
