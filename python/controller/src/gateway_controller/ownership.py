"""Who owns what (K1 design 7).

Four layers keep a second owner away from a Kubernetes-owned set. Two of them live on the data plane
(the node's start mode and its bootstrap `source`). The two here are the controller's: the claim on a
GatewayClass (layer 4) and the authorization of a node id as a live data-plane pod of a set the
controller serves (layer 3). The set id is a pure function of the cluster id and the Gateway's name,
so deleting and re-creating a Gateway keeps its history (design 7.2).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any
from uuid import UUID, uuid5

from gateway_controller.kube import GATEWAY_CLASSES, Conflict, KubeApi, NotFound
from gateway_controller.settings import SetConfig, Settings
from gateway_controller.trim import INSTALLATION_ANNOTATION

# The fixed namespace of the derived set ids. Changing it renames every set, so it never changes.
SET_NAMESPACE = UUID("c191b862-140c-4367-9953-fcbdef6ebb7d")
MAX_CLAIM_ATTEMPTS = 4

OURS = "ours"
FOREIGN = "foreign"
MISSING = "missing"
CONTENDED = "contended"


def set_id_for(cluster_id: str, namespace: str, name: str) -> UUID:
    """`uuid5` over `zaaf-gracia/kubernetes/<cluster_id>/<namespace>/<name>` (design 7.2)."""
    return uuid5(SET_NAMESPACE, f"zaaf-gracia/kubernetes/{cluster_id}/{namespace}/{name}")


def set_ids(settings: Settings) -> dict[UUID, SetConfig]:
    """Every configured set by its id. Two entries that derive one id are refused at start (S1)."""
    found = {set_id_for(settings.cluster_id, entry.gateway_namespace, entry.gateway_name): entry for entry in settings.sets}
    if len(found) != len(settings.sets):
        raise ValueError("two sets derive one set id")
    return found


def _holder(found: Mapping[str, Any]) -> str | None:
    annotations = found.get("metadata", {}).get("annotations")
    holder = annotations.get(INSTALLATION_ANNOTATION) if isinstance(annotations, dict) else None
    return holder if isinstance(holder, str) else None


async def claim_class(api: KubeApi, installation: str, name: str) -> str:
    """Layer 4. Returns `ours` when this installation holds the claim afterwards, `foreign` when another
    installation does, `missing` when the class is gone and `contended` when concurrent writers kept
    winning the race (the caller retries later).

    The claim is a merge patch that carries the `resourceVersion` it read, so two installations that
    start together cannot both write it: the loser gets a 409, reads again and finds the other's claim.
    The result is decided by a read, never by the answer to the patch: after the last attempt the class
    is read once more, so a patch that succeeded on it still ends as `ours`."""
    for attempt in range(MAX_CLAIM_ATTEMPTS + 1):
        try:
            current = await api.get(GATEWAY_CLASSES, name)
        except NotFound:
            return MISSING
        holder = _holder(current)
        if holder == installation:
            return OURS
        if holder is not None:
            return FOREIGN
        if attempt == MAX_CLAIM_ATTEMPTS:
            break
        version = current["metadata"]["resourceVersion"]
        try:
            await api.merge_patch(GATEWAY_CLASSES, name, {"metadata": {"resourceVersion": version, "annotations": {INSTALLATION_ANNOTATION: installation}}})
        except Conflict:
            continue
        except NotFound:
            return MISSING
    return CONTENDED


async def takeover_class(api: KubeApi, installation: str, name: str) -> str | None:
    """`gateway-controller takeover --class NAME` (S8): replaces whatever claim the class carries with this
    installation's. Returns the previous holder, or None when there was none. Raises `NotFound`."""
    for _ in range(MAX_CLAIM_ATTEMPTS):
        current = await api.get(GATEWAY_CLASSES, name)
        previous = _holder(current)
        patch = {"metadata": {"resourceVersion": current["metadata"]["resourceVersion"], "annotations": {INSTALLATION_ANNOTATION: installation}}}
        try:
            await api.merge_patch(GATEWAY_CLASSES, name, patch)
        except Conflict:
            continue
        return previous
    raise Conflict(409, "Conflict")


def node_set(settings: Settings, node_id: str) -> SetConfig | None:
    """The set whose StatefulSet `node_id` belongs to: the StatefulSet name, `-`, and digits (design
    11.2; no other pattern in K1). StatefulSet names are unique across sets, so there is one answer."""
    name, dash, ordinal = node_id.rpartition("-")
    if not dash or not (ordinal.isascii() and ordinal.isdigit()):
        return None
    return next((entry for entry in settings.sets if entry.data_plane.statefulset == name), None)


class Overflow(Exception):
    """A pod informer is over its cap: no new node id is authorized until it is not (design 9.3)."""


PodStore = Callable[[str, str], "PodLookup | None"]


class PodLookup:
    """What the registry needs of one pod informer: whether it is synced, in overflow, and a pod by name."""

    def __init__(self, get: Callable[[str, str], dict[str, Any] | None], synced: Callable[[], bool], overflow: Callable[[], bool]) -> None:
        self.get = get
        self.synced = synced
        self.overflow = overflow


class PodAuthorization:
    """Layer 3: a node id is accepted for a set when it is the set's StatefulSet name and an ordinal, a Pod
    of that name exists in the set's data-plane namespace with the set's labels, and the set is served now.

    A pod with a `deletionTimestamp` is still authorized: it drains for up to 75 s and may receive a last
    snapshot; only the `DELETED` event, which removes it from the store, revokes it (design 11.2).
    This is not the core's `NodeRegistry`: `lookup` is synchronous and raises `Overflow`, which is not a
    `SourceError`. A later adapter wraps it. For a new stream's Hello it maps `Overflow` to a refusal with
    `source_unhealthy`; for the recheck of an open stream it catches `Overflow` and keeps the stream
    (design 9.3: streams already open stay). The adapter catches `Overflow` explicitly."""

    def __init__(self, settings: Settings, pods: PodStore, active: Callable[[UUID], bool]) -> None:
        self.settings = settings
        self.pods = pods
        self.active = active

    def lookup(self, node_id: str) -> UUID | None:
        """The set id for `node_id`, or None. Raises `Overflow` when the pod informer cannot be trusted."""
        entry = node_set(self.settings, node_id)
        if entry is None:
            return None
        informer = self.pods(entry.data_plane.namespace, entry.data_plane.selector)
        if informer is None:
            return None
        if informer.overflow():
            raise Overflow
        if not informer.synced():
            raise Overflow
        pod = informer.get(entry.data_plane.namespace, node_id)
        if pod is None:
            return None
        labels = pod.get("metadata", {}).get("labels", {})
        if any(labels.get(key) != value for key, value in entry.data_plane.pod_labels):
            return None
        set_id = set_id_for(self.settings.cluster_id, entry.gateway_namespace, entry.gateway_name)
        return set_id if self.active(set_id) else None
