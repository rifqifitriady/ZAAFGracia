"""Reconcile of one Gateway (K1 design 9.5), and of a GatewayClass.

Idempotent: every step reads the informer stores, never the API, except the ledger, the Secrets and the
final status patch. The order of a Gateway is the design's:

1. a Gateway that is gone or being deleted retires its set (the snapshot goes, the streams are closed,
   the ledger entry keeps its history until `ledger.retention_seconds`);
2. the class must be ours and claimed by this installation, else the Gateway is ignored; a class that
   turns foreign retires every set of its Gateways at once;
3. a Gateway that no `sets[]` entry maps gets `Accepted=False` (reason `Pending`, message `not mapped`),
   and one over the Gateway cap the same reason with the message `limit exceeded`;
4. the adapter checks the supported surface and builds the document;
5. `gatewayd check` vets it; a refusal keeps the previous generation and says why;
6. the ledger allocates a generation if anything a node sees changed, and only then is the snapshot
   installed for the streams;
7. status is patched if it differs.

A condition that retrying cannot heal (an invalid listener, a Secret that is missing) is status, not an
error: the Gateway is reconciled again when it, or a Secret it names, changes. A condition that can heal
(the API, the ledger, the check program, a 409 on status) raises, and the queue retries the key with
backoff. A replica that does not lead reads and writes nothing; a leader whose ledger is not loaded reads it
again first, and retries the key while that fails. A pass that started in an earlier leader term installs nothing: the term is read before the
first await and handed to `Distribution.install`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, Literal, Protocol
from uuid import UUID

from gateway_distributor.digest import secrets_sha256
from gateway_distributor.snapshot import SetSnapshot

from gateway_controller.adapter import CERTIFICATE_INVALID, Adapted, SecretState, adapt
from gateway_controller.distribution import Distribution
from gateway_controller.kube import ApiError, ApiUnavailable, Conflict, KubeApi
from gateway_controller.ledger import (
    EpochBound,
    ForeignEntry,
    Ledger,
    LedgerUnavailable,
    NotLeader,
    Want,
)
from gateway_controller.logs import log
from gateway_controller.metrics import ControllerMetrics
from gateway_controller.ownership import FOREIGN, MISSING, OURS, claim_class, set_id_for
from gateway_controller.settings import Settings
from gateway_controller.status import (
    ACCEPTED,
    LIMIT_EXCEEDED,
    NOT_MAPPED,
    PROGRAMMED,
    Cond,
    StatusWriter,
    accepted_class,
    accepted_gateway,
    programmed,
)
from gateway_controller.tls_secrets import Loaded, TlsSecrets, bundle_within_limit
from gateway_controller.validate import CheckFailure, Validator

QueueKey = tuple[str, str, str]
Outcome = Literal["offered", "held", "lost"]


class Stores(Protocol):
    """What reconcile reads of the informers (trimmed objects, see `trim.py`)."""

    def gateway(self, namespace: str, name: str) -> dict[str, Any] | None: ...

    def over_cap(self, namespace: str, name: str) -> bool:
        """True for a Gateway of our class that did not fit the store (`LimitExceeded`)."""
        ...

    def gateway_class(self, name: str) -> dict[str, Any] | None: ...

    def gateway_keys(self) -> Iterable[tuple[str, str]]: ...


class Retry(Exception):
    """A condition that can heal (the ledger, the validator, a lost race): the queue retries the key with backoff.
    `counted` says the reconciler already counted it under a reason of its own, so the controller does not count it
    again as an exception."""

    def __init__(self, message: str, *, counted: bool = False) -> None:
        super().__init__(message)
        self.counted = counted


class Reconciler:
    def __init__(
        self,
        settings: Settings,
        api: KubeApi,
        stores: Stores,
        secrets: TlsSecrets,
        validator: Validator,
        ledger: Ledger,
        distribution: Distribution,
        status: StatusWriter,
        metrics: ControllerMetrics,
        *,
        recheck_nodes: Callable[[], None] = lambda: None,
    ) -> None:
        self.settings = settings
        self._api = api
        self._stores = stores
        self._secrets = secrets
        self._validator = validator
        self._ledger = ledger
        self._dist = distribution
        self._status = status
        self._metrics = metrics
        self._recheck = recheck_nodes
        self._verified: dict[UUID, str] = {}  # the content digest `gatewayd check` last accepted, per set
        self.foreign_classes: set[str] = set()

    def start_term(self) -> None:
        """A new leader term checks every document once: a digest accepted in an earlier term is not trusted."""
        self._verified.clear()

    # -- the queue's entry point --------------------------------------------------------------------------

    async def __call__(self, key: QueueKey) -> None:
        kind, namespace, name = key
        if kind == "Pod":
            self._recheck()
            return
        if not self._dist.leading():
            return  # a standby reads and writes nothing
        term = self._dist.term  # before the first await: a pass that straddles a Lease change installs nothing
        if not self._ledger.loaded:
            # The leader's ledger read failed earlier: nothing else reads it again, so this pass does. While
            # the read keeps failing the key is retried with backoff, not dropped.
            try:
                await self._ledger.ensure_loaded()
            except LedgerUnavailable as error:
                self._metrics.reconcile_errors.inc(reason="ledger_unavailable")
                raise Retry("the ledger could not be read", counted=True) from error
        if not self._dist.serving():
            return  # the Lease ended while the ledger was read
        if kind == "Gateway":
            await self._gateway(namespace, name, term)
        elif kind == "GatewayClass":
            await self._class(name)

    # -- what is served -------------------------------------------------------------------------------------

    def serves(self, set_id: UUID) -> bool:
        """True while the set's Gateway exists, is not being deleted, and is of a class this installation holds.
        The node registry asks this before it accepts a node of the set."""
        for entry in self.settings.sets:
            if set_id_for(self.settings.cluster_id, entry.gateway_namespace, entry.gateway_name) == set_id:
                gateway = self._stores.gateway(entry.gateway_namespace, entry.gateway_name)
                return gateway is not None and "deletionTimestamp" not in gateway["metadata"] and self._ours(gateway)
        return False

    def live_set_ids(self) -> set[UUID]:
        """The sets whose Gateway is in the stores, mapped and served by this installation; every other ledger entry is retired."""
        found: set[UUID] = set()
        for namespace, name in self._stores.gateway_keys():
            if self.settings.set_for(namespace, name) is None:
                continue
            gateway = self._stores.gateway(namespace, name)
            if gateway is not None and "deletionTimestamp" not in gateway["metadata"] and self._ours(gateway):
                found.add(set_id_for(self.settings.cluster_id, namespace, name))
        return found

    def _listed(self, class_name: str) -> bool:
        return not self.settings.classes or class_name in self.settings.classes

    def _ours(self, gateway: dict[str, Any]) -> bool:
        name = gateway["spec"]["gatewayClassName"]
        cls = self._stores.gateway_class(name)
        return cls is not None and self._listed(name) and cls["metadata"].get("installation") == self.settings.installation

    # -- GatewayClass ---------------------------------------------------------------------------------------

    async def _class(self, name: str) -> None:
        cls = self._stores.gateway_class(name)
        if cls is None or not self._listed(name):
            self.foreign_classes.discard(name)
            self._revoke_class(name)  # a class that is gone or not listed serves nothing
            return
        holder = cls["metadata"].get("installation")
        if holder is None:
            result = await claim_class(self._api, self.settings.installation, name)
            if result == MISSING:
                return
            if result != OURS and result != FOREIGN:
                raise Retry("the class claim kept losing a race")  # `contended`: the queue retries
            holder = self.settings.installation if result == OURS else ""
        if holder != self.settings.installation:
            if name not in self.foreign_classes:  # a transition, not every resync
                self.foreign_classes.add(name)
                self._metrics.ownership_conflicts.inc()
                log("class_claimed", level="warn", name=name, installation=holder or None)
            self._revoke_class(name)  # what this installation served under the class stops now, not at the next registry recheck
            return
        self.foreign_classes.discard(name)
        await self._status.gateway_class(name, cls["metadata"].get("generation", 0), accepted_class(bool(cls["spec"].get("parametersRef"))))

    def _revoke_class(self, class_name: str) -> None:
        """Takes back the snapshots and closes the streams of every set whose Gateway uses `class_name`."""
        for namespace, name in list(self._stores.gateway_keys()):
            gateway = self._stores.gateway(namespace, name)
            if gateway is not None and gateway["spec"].get("gatewayClassName") == class_name:
                self._retire(set_id_for(self.settings.cluster_id, namespace, name), namespace, name)

    # -- Gateway --------------------------------------------------------------------------------------------

    async def _gateway(self, namespace: str, name: str, term: int) -> None:
        set_id = set_id_for(self.settings.cluster_id, namespace, name)
        gateway = self._stores.gateway(namespace, name)
        if gateway is None:
            if self._stores.over_cap(namespace, name):
                wanted = {ACCEPTED: LIMIT_EXCEEDED, PROGRAMMED: Cond("False", "Invalid", "the Gateway is not served: the limit was reached")}
                await self._write_status(namespace, name, None, wanted)
                return
            self._retire(set_id, namespace, name)
            return
        if "deletionTimestamp" in gateway["metadata"]:
            self._retire(set_id, namespace, name)
            return
        if not self._ours(gateway):
            self._retire(set_id, namespace, name)  # it was ours before, or nothing is served and this does nothing
            return  # another class or another installation: no status
        meta = gateway["metadata"]
        generation = int(meta.get("generation", 0))
        entry = self.settings.set_for(namespace, name)
        if entry is None:
            self._retire(set_id, namespace, name)
            wanted = {ACCEPTED: NOT_MAPPED, PROGRAMMED: Cond("False", "Invalid", NOT_MAPPED.message)}
            await self._write_status(namespace, name, generation, wanted)
            return
        loaded, states = await self._secret_states(namespace, entry.tls_secrets)
        adapted = adapt(self.settings, entry, set_id, gateway, states)
        used = [loaded[secret] for secret in adapted.secret_names]
        if adapted.accepted and not bundle_within_limit(used):
            used = []
            adapted = adapt(self.settings, entry, set_id, gateway, {secret: CERTIFICATE_INVALID for secret in entry.tls_secrets})
        was = _was_programmed(gateway)
        if not adapted.accepted:
            await self._write(namespace, name, generation, adapted, None, set_id, was, accepted=False)
            return
        failure = await self._check(set_id, adapted)
        if failure is not None:
            await self._write(namespace, name, generation, adapted, failure, set_id, was, accepted=True)
            return
        outcome = await self._publish(set_id, meta, adapted, used, term)
        if outcome == "lost":
            if self._dist.serving():
                raise Retry("the leader term changed while this ran")  # the lease came back: reconcile again in the new term
            return  # leadership ended while this ran; the next leader reconciles again
        await self._write(namespace, name, generation, adapted, None, set_id, was, accepted=True)
        if outcome == "held":
            raise Retry("the source is not healthy, so the snapshot was kept back; it is offered when the key is retried")

    def _retire(self, set_id: UUID, namespace: str, name: str) -> None:
        had = self._dist.installed(set_id) is not None
        self._dist.uninstall(set_id)
        closed = self._dist.close_set(set_id)
        self._verified.pop(set_id, None)
        self._metrics.sets.set(len(self.live_set_ids()))
        if had or closed:
            log("set_retired", set_id=set_id, namespace=namespace, name=name)

    async def _secret_states(self, namespace: str, names: Iterable[str]) -> tuple[dict[str, Loaded], dict[str, SecretState]]:
        """The Secrets of the set as the reader holds them: the loaded ones by name, and for the adapter the
        ids of each loaded one or the code the others failed with. A Secret never read is read first; one that
        still cannot be read is a failure that can heal, not a certificate that is invalid."""
        names = tuple(names)
        if names and not self._secrets.known(namespace, names):
            await self._secrets.refresh(namespace, names)
            if not self._secrets.known(namespace, names):
                self._metrics.reconcile_errors.inc(reason="secret_unavailable")
                raise Retry("a TLS Secret could not be read", counted=True)
        loaded: dict[str, Loaded] = {}
        refs: dict[str, SecretState] = {}
        for name, state in self._secrets.states(namespace, names).items():
            if isinstance(state, Loaded):
                loaded[name] = state
                refs[name] = state.refs
            else:
                refs[name] = state  # type: ignore[assignment]  # a fixed code of `adapter.SECRET_CODES`
        return loaded, refs

    async def _check(self, set_id: UUID, adapted: Adapted) -> str | None:
        """None when `gatewayd check` accepts the document (a digest it accepted before is not checked again),
        else `CODE at /pointer`. A runner that cannot run raises: the source is unhealthy and the key is retried."""
        if self._verified.get(set_id) == adapted.sha256:
            return None
        try:
            verdict = await self._validator.check(adapted.content)
        except CheckFailure as failure:
            self._metrics.reconcile_errors.inc(reason="validator_unavailable")
            raise Retry(f"the node check could not run ({failure.kind})", counted=True) from failure
        if verdict.valid:
            self._verified[set_id] = adapted.sha256
            return None
        self._metrics.reconcile_errors.inc(reason="check_failed")
        log("check_failed", level="error", set_id=set_id, error_codes=[f.code for f in verdict.findings], content_sha256=adapted.sha256)
        return verdict.first()

    async def _publish(self, set_id: UUID, meta: dict[str, Any], adapted: Adapted, used: list[Loaded], term: int) -> Outcome:
        """Allocates the generation if anything a node sees changed, then installs the snapshot. The pins are
        those of the Secrets the document uses, in id order. `held`: this replica leads but the source is not
        healthy, so the snapshot is stored and not offered, and the caller retries the key. `lost`: leadership
        or the leader term ended, nothing was installed."""
        pins = tuple(sorted((pin for item in used for pin in item.pins), key=lambda held: held.pin.secret_id))
        binding = secrets_sha256([(p.pin.secret_id, str(p.pin.version), p.pin.sha256) for p in pins]).hex()
        want = Want(meta["namespace"], meta["name"], meta.get("uid", ""), adapted.sha256, binding, self.settings.source_lease_seconds)
        try:
            entry = await self._ledger.allocate(set_id, want, self._dist.highest_reported(set_id))
        except NotLeader:
            return "lost"
        except LedgerUnavailable as error:  # includes a corrupt entry and a full ConfigMap
            self._metrics.reconcile_errors.inc(reason="ledger_unavailable")
            raise Retry("the ledger is not available", counted=True) from error
        except (EpochBound, ForeignEntry) as error:
            self._metrics.reconcile_errors.inc(reason="ledger_unavailable")
            log("ledger_refused", level="error", set_id=set_id, reason=type(error).__name__)
            raise Retry(type(error).__name__, counted=True) from error
        snapshot = SetSnapshot(
            set_id, entry.epoch, entry.generation, bytes.fromhex(adapted.sha256), adapted.content, adapted.required,
            self.settings.source_lease_seconds, pins, "kubernetes",
        )  # fmt: skip
        offered = self._dist.install(snapshot, term=term)
        label = f"{meta['namespace']}/{meta['name']}"
        self._metrics.set_generation.set(entry.generation, set=label)
        self._metrics.set_ready_nodes.set(self._dist.report(set_id).current, set=label)
        self._metrics.sets.set(len(self.live_set_ids()))
        if offered:
            return "offered"
        return "lost" if term != self._dist.term or not self._dist.serving() else "held"

    async def _write(
        self,
        namespace: str,
        name: str,
        generation: int,
        adapted: Adapted,
        failure: str | None,
        set_id: UUID,
        was_programmed: bool,
        *,
        accepted: bool,
    ) -> None:
        wanted: dict[str, Cond | None] = {
            ACCEPTED: accepted_gateway(adapted),
            PROGRAMMED: programmed(
                accepted=accepted,
                check_failure=failure,
                report=self._dist.report(set_id),
                generation=generation,
                healthy=self._dist.healthy(),
                in_grace=self._dist.in_grace(),
                was_programmed=was_programmed,
            ),
        }
        await self._write_status(namespace, name, generation, wanted)

    async def _write_status(self, namespace: str, name: str, generation: int | None, wanted: dict[str, Cond | None]) -> None:
        """The status patch. The writer looks at the leader gate before each read and patch; a 409 that
        survives its re-read, or an API that fails, raises for the queue's backoff."""
        try:
            await self._status.gateway(namespace, name, generation, wanted)
        except Conflict:
            self._metrics.reconcile_errors.inc(reason="status_conflict")
            raise
        except (ApiError, ApiUnavailable):
            self._metrics.reconcile_errors.inc(reason="other")
            raise


def _was_programmed(gateway: dict[str, Any]) -> bool:
    conditions = gateway.get("status", {}).get("conditions", [])
    return any(c.get("type") == PROGRAMMED and c.get("status") == "True" for c in conditions)
