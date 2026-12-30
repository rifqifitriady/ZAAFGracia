"""Conditions and how they are written (K1 design 12).

K1 writes three conditions: `Accepted` on a GatewayClass, `Accepted` and `Programmed` on a Gateway. Every
condition carries `observedGeneration` equal to the generation that was reconciled, a patch is skipped when
nothing would change (a quiet cluster writes nothing), and only the leader writes.

`Programmed=True` comes only from what a node reported: its ACK of the current `(epoch, generation)`, or the
same revision in its `Hello`. The text of a message names a listener and a fixed code, a capability name or a
node-check code and pointer; it never echoes text from a Gateway, a Secret or a node. The few pieces that
come from outside (a node's NACK codes, a capability name, the pointer of a refused document) are reduced to
a closed alphabet and a length before they are put into a sentence.

Every reason is one the Gateway API defines (`Accepted`, `Programmed`, `Pending`, `Invalid`,
`InvalidParameters`, `ListenersNotValid`, `UnsupportedAddress`). A situation that has no reason of its own
(a Gateway no set maps, a Gateway over the limit, an unhealthy source, a Gateway whose nodes are gone) uses
`Pending` and says what it is at the start of the message; a program reads the status and the reason, a
person reads the message.

The writer takes a `leading` gate and looks at it before every read and before every patch, so a replica
that lost the Lease while a write was under way does not send the patch (the `resourceVersion` precondition
protects against another writer, not against a stale leader).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from gateway_controller.adapter import Adapted
from gateway_controller.distribution import MAX_NACK_CODES, UNKNOWN_CODE, SetReport
from gateway_controller.kube import GATEWAY_CLASSES, GATEWAYS, ApiError, ApiUnavailable, Conflict, KubeApi, Resource
from gateway_controller.logs import log
from gateway_controller.metrics import ControllerMetrics
from gateway_controller.validate import CODE_RE

ACCEPTED = "Accepted"
PROGRAMMED = "Programmed"
OUR_TYPES = (ACCEPTED, PROGRAMMED)

# Reasons: the Gateway API's own.
R_ACCEPTED = "Accepted"
R_PROGRAMMED = "Programmed"
R_PENDING = "Pending"
R_INVALID = "Invalid"
R_INVALID_PARAMETERS = "InvalidParameters"

MAX_MESSAGE = 1024  # characters; the API allows 32768 bytes
MAX_CAPABILITIES = 8  # capability names named in one message
MAX_NAME = 64
MAX_POINTER = 200

_NAME_OUT = re.compile(r"[^A-Za-z0-9_.-]")
_POINTER_OUT = re.compile(r"[^A-Za-z0-9_./~ -]")


@dataclass(frozen=True)
class Cond:
    status: str  # "True" | "False" | "Unknown"
    reason: str
    message: str = ""


def accepted_class(parameters_ref: bool) -> Cond:
    if parameters_ref:
        return Cond("False", R_INVALID_PARAMETERS, "parametersRef is not supported")
    return Cond("True", R_ACCEPTED, "the class is served by this controller")


def accepted_gateway(adapted: Adapted) -> Cond:
    if adapted.accepted:
        return Cond("True", R_ACCEPTED, "every listener is supported")
    return Cond("False", adapted.reason or "ListenersNotValid", adapted.message())


NOT_MAPPED = Cond("False", R_PENDING, "not mapped: no set of the controller configuration maps this Gateway")
LIMIT_EXCEEDED = Cond("False", R_PENDING, "limit exceeded: more Gateways of this class than the controller serves")


def _codes(codes: tuple[str, ...]) -> str:
    """NACK codes as a node sent them (already bounded when stored; bounded again here, because a message is
    a place where nothing is trusted): each one an upper-case word or `UNKNOWN`, at most `MAX_NACK_CODES`."""
    kept = [code if CODE_RE.fullmatch(code) else UNKNOWN_CODE for code in codes[:MAX_NACK_CODES]]
    return ", ".join(dict.fromkeys(kept)) or "NACK"


def _capabilities(names: tuple[str, ...]) -> str:
    cleaned = [_NAME_OUT.sub("", name)[:MAX_NAME] or "?" for name in names[:MAX_CAPABILITIES]]
    extra = len(names) - len(cleaned)
    return ", ".join(cleaned) + (f" and {extra} more" if extra > 0 else "")


def programmed(
    *,
    accepted: bool,
    check_failure: str | None,
    report: SetReport | None,
    generation: int,
    healthy: bool,
    in_grace: bool,
    was_programmed: bool,
) -> Cond | None:
    """The `Programmed` condition, or None to leave the existing one alone (the 30 s grace after a leader
    change, while nodes reconnect and report). `check_failure` is `CODE at /pointer` of a document the
    node check refused. `generation` is the generation being reconciled; a node's report is already matched
    to the current snapshot by `Distribution.report`."""
    if not accepted:
        return Cond("False", R_INVALID, "the Gateway is not accepted; the previous configuration stays in place")
    if check_failure:
        return Cond("False", R_INVALID, f"the generated document did not pass the node check ({_POINTER_OUT.sub('', check_failure)[:MAX_POINTER]}); the previous configuration stays")
    if not healthy:
        return Cond("Unknown", R_PENDING, "source unhealthy: the source is not healthy, so nothing is sent")
    if report is not None and report.current > 0:
        return Cond("True", R_PROGRAMMED, f"{report.current} of {report.connected} connected node(s) run this generation")
    if report is not None and report.nack is not None:
        codes = _codes(report.nack.codes)
        if report.nack.permanent:
            return Cond("False", R_INVALID, f"a node refused this generation ({codes})")
        if report.nack.restart_required:
            return Cond("False", R_PENDING, "a node needs a restart to apply this generation (RESTART_REQUIRED)")
    if report is not None and report.missing:
        return Cond("False", R_PENDING, f"a connected node lacks the capability {_capabilities(report.missing)}")
    if in_grace:
        return None
    if report is not None and report.connected > 0:
        return Cond("False", R_PENDING, "waiting for a connected node to apply this generation")
    if was_programmed:
        return Cond("Unknown", R_PENDING, "no ready node: no connected node has reported this generation")
    return Cond("False", R_PENDING, "waiting for the first node")


def _now() -> str:
    return datetime.fromtimestamp(time.time(), UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _text(value: str) -> str:
    """A message as written: printable characters only, cut at `MAX_MESSAGE`."""
    return "".join(ch for ch in value if ch.isprintable())[:MAX_MESSAGE]


def merged(existing: list[dict[str, Any]], wanted: Mapping[str, Cond | None], generation: int, now: str) -> list[dict[str, Any]] | None:
    """`existing` with our conditions set to `wanted` (None keeps the one there); None when nothing changes.
    Conditions of other types stay, in place: a merge patch replaces the whole array."""
    result = [dict(item) for item in existing if isinstance(item, dict)]
    changed = False
    for kind in OUR_TYPES:
        cond = wanted.get(kind)
        if cond is None:
            continue
        message = _text(cond.message)
        position = next((i for i, item in enumerate(result) if item.get("type") == kind), None)
        old = result[position] if position is not None else None
        same = old is not None and (old.get("status"), old.get("reason"), old.get("message"), old.get("observedGeneration")) == (cond.status, cond.reason, message, generation)
        if same:
            continue
        stamp = old.get("lastTransitionTime", now) if old is not None and old.get("status") == cond.status else now
        new = {"type": kind, "status": cond.status, "reason": cond.reason, "message": message, "observedGeneration": generation, "lastTransitionTime": stamp}
        if position is None:
            result.append(new)
        else:
            result[position] = new
        changed = True
    return result if changed else None


class StatusWriter:
    """Writes our conditions. `leading` says whether this replica holds the Lease right now; when it does not,
    nothing is read or patched and the answer is `skipped`."""

    def __init__(self, api: KubeApi, metrics: ControllerMetrics, *, now: Callable[[], str] = _now, leading: Callable[[], bool] = lambda: True) -> None:
        self._api = api
        self._metrics = metrics
        self._now = now
        self._leading = leading

    async def gateway(self, namespace: str, name: str, generation: int | None, wanted: Mapping[str, Cond | None]) -> str:
        """Writes our conditions on a Gateway; returns `written`, `unchanged` or `skipped` (not the leader), or raises
        `Conflict` after a second 409. The live object is read first, so conditions of other types survive; a 409
        re-reads once. `generation` None records the generation of the object that was read."""
        return await self._write(GATEWAYS.at(namespace), name, "Gateway", generation, wanted)

    async def gateway_class(self, name: str, generation: int | None, accepted: Cond) -> str:
        return await self._write(GATEWAY_CLASSES, name, "GatewayClass", generation, {ACCEPTED: accepted})

    async def _write(self, resource: Resource, name: str, kind: str, generation: int | None, wanted: Mapping[str, Cond | None]) -> str:
        result = "conflict"
        try:
            for _ in range(2):
                if not self._leading():
                    result = "skipped"
                    break
                live = await self._api.get(resource, name)
                metadata = live.get("metadata")
                version = metadata.get("resourceVersion") if isinstance(metadata, dict) else None
                if not isinstance(version, str):
                    raise ApiUnavailable("bad_response")
                status = live.get("status")
                conditions = status.get("conditions", []) if isinstance(status, dict) else []
                observed = generation if generation is not None else metadata.get("generation")
                if not isinstance(observed, int) or isinstance(observed, bool):
                    observed = 0
                updated = merged(conditions if isinstance(conditions, list) else [], wanted, observed, self._now())
                if updated is None:
                    result = "unchanged"
                    break
                if not self._leading():  # the Lease can be lost while the read was under way
                    result = "skipped"
                    break
                patch = {"metadata": {"resourceVersion": version}, "status": {"conditions": updated}}
                try:
                    await self._api.patch_status(resource, name, patch)
                except Conflict:
                    continue
                result = "written"
                log("status_written", kind=kind, namespace=resource.namespace, name=name, generation=observed)
                break
        except (ApiError, ApiUnavailable):
            self._metrics.status_writes.inc(kind=kind, result="error")
            raise
        self._metrics.status_writes.inc(kind=kind, result=result)
        if result == "conflict":
            raise Conflict(409, "Conflict")
        return result
