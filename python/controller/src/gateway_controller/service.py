"""The service: everything that joins the controller to the distributor core (K1 design 4.1, 8.1, 11.3, 15).

`build` creates the parts and puts them on a `Controller`: the ledger, the TLS Secret readers, the node
check runner, the distribution host, the reconciler and the core itself. The service then follows the
leader's term:

* `open`/`close` surround the process. The core listens on every replica (a standby refuses every node with
  `UNAVAILABLE not_leader`), and `close` ends the streams while the Lease is still held.
* `started` reads the ledger again whatever the replica remembers (under the writers' lock), then the
  controller queues every key. `stopped` halts the distribution in one synchronous step (the open streams
  are closed and nothing queued for them is written), and only then ends the tasks and drops what the term held.
* on every replica, leader or standby, a self-check asks the check program for its version every 30 seconds
  while it looks runnable. While it looks broken, the self-check runs `check` on a fixed document
  (`adapter.SELF_CHECK_DOCUMENT`) every second instead: any verdict shows that the program works again, so a
  failure found by a check is cleared even when no reconcile has a new document to check (a reverted or
  deleted Gateway, a standby), and readiness recovers without a Lease. It only reads and publishes; nothing it
  does acts on a node.
* a monitor ticks once a second while leading. When the source turns unhealthy it halts the distribution at once and does not wait for the core's next
  heartbeat tick; when it turns healthy again it queues every key, so the snapshots the unhealthy period
  held back are offered.

Source health is the conjunction of design 11.3, computed by `distribution.source_reasons`; the same
reasons feed the gate the core reads and the gauges.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from gateway_distributor.server import DistributorCore, ListenUnavailable

from gateway_controller.adapter import SELF_CHECK_DOCUMENT
from gateway_controller.controller import Controller
from gateway_controller.distribution import LEASE_FRESH_SECONDS, Distribution, make_core, source_reasons
from gateway_controller.kube import KubeApi
from gateway_controller.ledger import Ledger, LedgerUnavailable
from gateway_controller.logs import log
from gateway_controller.metrics import SOURCE_REASONS, ControllerMetrics
from gateway_controller.ownership import PodAuthorization, PodLookup, set_ids
from gateway_controller.reconcile import Reconciler
from gateway_controller.settings import Settings
from gateway_controller.status import StatusWriter
from gateway_controller.tls_secrets import TlsSecrets
from gateway_controller.validate import CheckFailure, Validator

MONITOR_SECONDS = 1.0
RECHECK_SECONDS = 60.0  # the periodic registry recheck that backs up the pod events
COLLECT_SECONDS = 60.0
SELF_CHECK_SECONDS = 30.0  # how often the node check program is asked for its version while it looks runnable (every monitor tick while it looks broken)


class InformerStores:
    """The informer stores as `reconcile.Stores` reads them."""

    def __init__(self, controller: Controller) -> None:
        self._controller = controller

    def _informer(self, namespace: str) -> Any:
        return next((i for i in self._controller.gateways if i.resource.namespace == namespace), None)

    def gateway(self, namespace: str, name: str) -> dict[str, Any] | None:
        informer = self._informer(namespace)
        return informer.store.get((namespace, name)) if informer is not None else None

    def over_cap(self, namespace: str, name: str) -> bool:
        informer = self._informer(namespace)
        return informer is not None and (namespace, name) in informer.store.overflow

    def gateway_class(self, name: str) -> dict[str, Any] | None:
        return self._controller.classes.store.get(("", name))

    def gateway_keys(self) -> list[tuple[str, str]]:
        keys = [key for informer in self._controller.gateways for key in informer.store.keys()]
        return keys + [key for informer in self._controller.gateways for key in informer.store.overflow]


class Service:
    def __init__(
        self,
        controller: Controller,
        settings: Settings,
        api: KubeApi,
        *,
        monitor_seconds: float = MONITOR_SECONDS,
        recheck_seconds: float = RECHECK_SECONDS,
        collect_seconds: float = COLLECT_SECONDS,
        self_check_seconds: float = SELF_CHECK_SECONDS,
        wall: Callable[[], float] = time.time,
    ) -> None:
        assert settings.distributor is not None, "the service needs the `distributor` settings"
        self.controller = controller
        self.settings = settings
        self.metrics: ControllerMetrics = controller.metrics
        self._monitor_seconds, self._recheck_seconds, self._collect_seconds = monitor_seconds, recheck_seconds, collect_seconds
        self._self_check_seconds = self_check_seconds
        self._self_checked = time.monotonic()
        elector = controller.elector
        self.ledger = Ledger(
            api, namespace=settings.namespace, config_map=settings.ledger.config_map, installation=settings.installation, cluster_id=settings.cluster_id,
            may_write=lambda: elector.is_leader and elector.lease_age() <= LEASE_FRESH_SECONDS,
            retention_seconds=settings.ledger.retention_seconds, wall=wall, metrics=self.metrics,
        )  # fmt: skip
        self.secrets = TlsSecrets(api, settings, self.metrics, self._secret_changed)
        self.validator = Validator(settings.validator.binary, timeout=float(settings.validator.timeout_seconds))
        stores = InformerStores(controller)
        self.dist = Distribution(
            settings, PodAuthorization(settings, self._pod_store(), lambda set_id: self.reconciler.serves(set_id)), self.ledger, self.metrics,
            leading=lambda: elector.is_leader, reasons=self.reasons, on_change=self._nodes_changed,
        )  # fmt: skip
        self.reconciler = Reconciler(
            settings, api, stores, self.secrets, self.validator, self.ledger, self.dist, StatusWriter(api, self.metrics, leading=self.dist.serving), self.metrics,
            recheck_nodes=self.recheck,
        )  # fmt: skip
        self.core: DistributorCore = make_core(settings, self.dist)
        self._set_keys = {set_id: ("Gateway", entry.gateway_namespace, entry.gateway_name) for set_id, entry in set_ids(settings).items()}
        self._tasks: list[asyncio.Task[None]] = []
        self._self_check_task: asyncio.Task[None] | None = None
        self._stop_secrets = asyncio.Event()
        self._was_healthy = False
        controller.reconciler = self.reconciler
        controller.service = self

    # -- wiring helpers --------------------------------------------------------------------------------------

    def _pod_store(self) -> Callable[[str, str], PodLookup | None]:
        by_watch = dict(zip(self.settings.pod_watches(), self.controller.pods, strict=True))

        def lookup(namespace: str, selector: str) -> PodLookup | None:
            informer = by_watch.get((namespace, selector))
            if informer is None:
                return None
            return PodLookup(lambda ns, name: informer.store.get((ns, name)), lambda: informer.synced, lambda: informer.overflow)

        return lookup

    def _secret_changed(self, namespace: str, name: str) -> None:
        for entry in self.settings.sets:
            if entry.gateway_namespace == namespace and name in entry.tls_secrets:
                self._enqueue(("Gateway", namespace, entry.gateway_name))

    def _nodes_changed(self, set_id: UUID) -> None:
        key = self._set_keys.get(set_id)
        if key is not None:
            self._enqueue(key)

    def _enqueue(self, key: tuple[str, str, str]) -> None:
        if self.controller.elector.is_leader:
            self.controller.queue.add(key)

    def recheck(self) -> None:
        self.dist.recheck_nodes(self.core)

    # -- health -------------------------------------------------------------------------------------------------

    def reasons(self) -> list[str]:
        elector = self.controller.elector
        leading = elector.is_leader
        return source_reasons(
            leading=leading,
            lease_age=elector.lease_age(),
            informers=self.controller.informers(),
            ledger_ok=self.ledger.loaded or not leading,
            validator_ok=self.validator.runnable,
        )

    async def readiness_reasons(self) -> list[str]:
        reasons = set(await self.core.ready_reasons())
        if self.reconciler.foreign_classes:
            reasons.add("class_claimed")
        if not self.validator.runnable:
            reasons.add("validator_unavailable")
        if self.controller.elector.is_leader and not self.ledger.loaded:
            reasons.add("ledger_unavailable")
        return sorted(reasons)

    def _publish_health(self, reasons: list[str]) -> None:
        self.metrics.source_healthy.set(0 if reasons else 1)
        for reason in SOURCE_REASONS:
            self.metrics.source_unhealthy_reason.set(1 if reason in reasons else 0, reason=reason)

    # -- the hooks of the controller ------------------------------------------------------------------------------

    async def _version(self) -> None:
        """Asks the check program for its version; a good answer is published on `gateway_controller_info`."""
        text = await self.validator.version()
        self.metrics.set_gatewayd_version(text.removeprefix("gatewayd "))

    async def open(self) -> None:
        try:
            await self._version()
        except CheckFailure:
            log("validator_unavailable", level="error", reason=self.validator.last_failure)
        self._self_checked = time.monotonic()
        try:
            await self.core.start()
        except ListenUnavailable:
            await self.core.stop()  # a partial start is closed here; `main` exits 3
            raise
        self._publish_health(self.reasons())
        self._self_check_task = self.controller._supervised(asyncio.create_task(self._self_check_loop()), "service-self-check")

    async def started(self) -> None:
        self.dist.start_leading()
        self.reconciler.start_term()  # every document is checked once in the new term
        self._was_healthy = False
        try:
            await self.ledger.reload()  # not `ensure_loaded`: a copy read in an earlier term is not trusted
        except LedgerUnavailable:
            log("ledger_unavailable", level="error")  # the monitor retries; the source is unhealthy meanwhile
        self._stop_secrets = asyncio.Event()
        for name, coroutine in (
            ("secrets", self.secrets.run(self._stop_secrets)),
            ("monitor", self._monitor()),
            ("recheck", self._every(self._recheck_seconds, self._recheck_once)),
            ("collect", self._every(self._collect_seconds, self._collect_once)),
        ):
            self._tasks.append(self.controller._supervised(asyncio.create_task(coroutine), f"service-{name}"))

    async def stopped(self) -> None:
        self.dist.halt("not_leader")  # synchronous: nothing queued for a stream is written after this
        self._stop_secrets.set()
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.dist.forget_view()
        self.secrets.forget()  # no key material stays in memory on a replica that does not lead
        self.ledger.unload()
        self.reconciler.foreign_classes.clear()  # a standby reconciles no class, so it does not report one as claimed
        self._was_healthy = False
        self._publish_health(self.reasons())

    async def close(self) -> None:
        task, self._self_check_task = self._self_check_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.core.stop()

    # -- loops ----------------------------------------------------------------------------------------------------------

    async def _monitor(self) -> None:
        while True:
            await self.tick()
            await asyncio.sleep(self._monitor_seconds)

    async def _self_check_loop(self) -> None:
        while True:
            await self.self_check()
            await asyncio.sleep(self._monitor_seconds)

    async def self_check(self) -> None:
        """While the check program looks runnable, asks it for its version when the last look is old, so a program
        that vanished is found here and not only by the next reconcile. While it looks broken, checks the fixed
        self-check document at every call: a verdict, valid or not, clears what any earlier run found (a check
        without a verdict included), so the source recovers on its own once the program works. It runs on every
        replica: a standby never checks a Gateway, and a leader may have nothing new to check."""
        if self.validator.runnable:
            if time.monotonic() - self._self_checked < self._self_check_seconds:
                return
            self._self_checked = time.monotonic()
            with contextlib.suppress(CheckFailure):
                await self._version()
        else:
            self._self_checked = time.monotonic()
            with contextlib.suppress(CheckFailure):
                await self.validator.check(SELF_CHECK_DOCUMENT)
        self._publish_health(self.reasons())

    async def tick(self) -> None:
        """One look at the source (the monitor calls it every second; tests call it directly)."""
        if self.controller.elector.is_leader and not self.ledger.loaded:
            with contextlib.suppress(LedgerUnavailable):
                await self.ledger.ensure_loaded()
        reasons = self.reasons()
        self._publish_health(reasons)
        healthy = not reasons
        if self._was_healthy and not healthy:
            self.dist.halt("source_unhealthy" if self.dist.serving() else "not_leader")
            log("source_health_changed", level="warn", healthy=False, reasons=reasons)
        elif healthy and not self._was_healthy:
            log("source_health_changed", healthy=True)
            for key in self.controller.all_keys():
                self._enqueue(key)  # what was held back while unhealthy is offered again
        self._was_healthy = healthy

    async def _every(self, seconds: float, action: Callable[[], Awaitable[None]]) -> None:
        while True:
            await asyncio.sleep(seconds)
            await action()

    async def _recheck_once(self) -> None:
        self.recheck()

    def _classes_and_gateways_synced(self) -> bool:
        """What `live_set_ids` reads: until both stores are complete, a Gateway of ours looks absent or foreign and
        its set would be marked retired."""
        return self.controller.classes.synced and all(informer.synced for informer in self.controller.gateways)

    async def _collect_once(self) -> None:
        if self._classes_and_gateways_synced() and self.ledger.loaded and not self.reasons():
            try:
                await self.ledger.collect(self.reconciler.live_set_ids())
            except LedgerUnavailable:
                log("ledger_unavailable", level="error")
            except Exception as error:  # a failed housekeeping pass is retried at the next one
                log("ledger_collect_failed", level="error", reason=type(error).__name__)


def build(controller: Controller, settings: Settings, api: KubeApi) -> Service | None:
    """The service for a configuration that has a `distributor`; None otherwise (the observer)."""
    return Service(controller, settings, api) if settings.distributor is not None else None
