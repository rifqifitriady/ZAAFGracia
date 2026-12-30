"""Wiring: informers, the work queue, leader election, health and metrics (K1 design sections 5, 8, 9, 15).

Every replica runs the informers, so a new leader starts from warm stores. Only the leader runs workers
and the resync. The handler a worker calls is a `Reconciler`; without a `service` the controller only
observes (it records that a key was taken). With one (`gateway_controller.service.Service`, built by
`main` when the configuration has a `distributor`) the reconcile loop, the distributor, the ledger and the
status writer join the leader scope through four hooks: `open` and `close` around the whole run, `started`
and `stopped` around each term of leadership.

Two rules live here. The own-class Gateway cap is shared between the watched namespaces by
`fair_shares`: every namespace is guaranteed an equal share, and what a namespace does not use can be
borrowed by the others until its owner needs it back; the result depends on the demands only, never
on which informer listed first. And a task that dies (an informer, the elector, a worker, the resync)
ends the process with an error, so the kubelet restarts it: a controller that looks alive and does
nothing is the worse failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from gateway_controller import __version__, health
from gateway_controller.kube import GATEWAY_CLASSES, GATEWAYS, PODS, KubeApi
from gateway_controller.leader import LeaderConfig, LeaderElector, make_identity
from gateway_controller.logs import log
from gateway_controller.metrics import ControllerMetrics
from gateway_controller.queue import Key as QueueKey
from gateway_controller.queue import WorkQueue, resync_loop, run_worker
from gateway_controller.reconcile import Retry
from gateway_controller.settings import Settings
from gateway_controller.trim import class_trim, gateway_trim, pod_trim
from gateway_controller.watch import DEFAULT_TIMINGS, Informer, Timings
from gateway_controller.watch import Key as ObjectKey

RELEASE_TIMEOUT_SECONDS = 10.0
SYNC_POLL_SECONDS = 0.05
RELIST_CONCURRENCY = 1  # informers that may read a list at the same time: the memory of a relist is held once, not once per namespace
READY_RELIST_GRACE_SECONDS = 15.0  # an informer that was synced and is relisting stays ready this long (design 11.3: a quick relist does not flip it)
DEFAULT_MAX_PODS = 2000  # per data-plane namespace (design 9.3); the sets set the real number


@dataclass(frozen=True)
class PodWatch:
    """One data-plane namespace to watch and the equality selector of its pods. The config file has no key
    for these; the service derives them from the sets, and tests pass them in."""

    namespace: str
    label_selector: str


def fair_shares(demands: Mapping[str, int], capacity: int) -> dict[str, int]:
    """Max-min fair division of `capacity` slots between namespaces that want `demands[name]` each.

    Every namespace is guaranteed an equal share before any other may borrow what it does not use:
    the namespaces are served from the smallest demand up, each getting at most an equal share of
    what is left. The order is by demand and then by name, so the answer depends on nothing else."""
    shares: dict[str, int] = {}
    left = capacity
    remaining = len(demands)
    for name, demand in sorted(demands.items(), key=lambda item: (item[1], item[0])):
        share = min(demand, left // remaining)
        shares[name] = share
        left -= share
        remaining -= 1
    return shares


class Reconciler(Protocol):
    async def __call__(self, key: QueueKey) -> None: ...


class LeaderService(Protocol):
    """What the controller asks of the service (see `service.py`)."""

    async def open(self) -> None:
        """Before anything runs: the distributor starts listening (every replica; a standby refuses nodes)."""

    async def started(self) -> None:
        """This replica became the leader: runs before any key is queued."""

    async def stopped(self) -> None:
        """This replica stopped leading (the Lease was lost or released): runs before the workers are cancelled."""

    async def close(self) -> None:
        """The process is stopping: the streams are closed and flushed before the Lease is released."""

    async def readiness_reasons(self) -> list[str]: ...


@dataclass
class ObserveOnly:
    """The observer handler: records the keys it was given. The service replaces it with the reconcile of 9.5."""

    seen: list[QueueKey] = field(default_factory=list)

    async def __call__(self, key: QueueKey) -> None:
        self.seen.append(key)


class _QueueMetrics:
    def __init__(self, metrics: ControllerMetrics) -> None:
        self.metrics = metrics

    def depth(self, value: int) -> None:
        self.metrics.queue_depth.set(value)

    def retry(self) -> None:
        self.metrics.queue_retries.inc()

    def dropped(self) -> None:
        self.metrics.queue_dropped.inc()


class ListenUnavailable(Exception):
    """The health address cannot be bound."""


class TaskDied(Exception):
    """An internal task ended on its own. The process exits with an error and the kubelet restarts it."""


class Controller:
    def __init__(
        self,
        settings: Settings,
        api: KubeApi,
        *,
        reconciler: Reconciler | None = None,
        timings: Timings = DEFAULT_TIMINGS,
        clock: Callable[[], float] = time.monotonic,
        identity: str | None = None,
        pod_watches: Sequence[PodWatch] = (),
        max_pods: int = DEFAULT_MAX_PODS,
        relist_concurrency: int = RELIST_CONCURRENCY,
        service: LeaderService | None = None,
    ) -> None:
        self.settings = settings
        self.api = api
        self.reconciler: Reconciler = reconciler or ObserveOnly()
        self.service = service
        self.metrics = ControllerMetrics(__version__)
        limits = settings.limits
        # Every key the informers can report, twice (a key of a deleted object waits to be processed): the
        # classes, the stored Gateways of all namespaces together, and for every informer its overflow
        # keys (at most one cap each) and, for pods, its store. The cap is never reached below those
        # bounds, so a refusal always means a bug or an event storm.
        keys = limits.max_classes + (1 + len(settings.watch_namespaces)) * limits.max_gateways + 2 * len(pod_watches) * max_pods
        self.queue = WorkQueue(cap=2 * keys, clock=clock, metrics=_QueueMetrics(self.metrics))
        self._list_slots = asyncio.Semaphore(relist_concurrency)
        self.own_classes: frozenset[str] = frozenset()
        self._leader_tasks: list[asyncio.Task[None]] = []
        self._leading = False  # keys are queued only while leading: a standby has no worker to take them
        self._health: asyncio.Server | None = None
        self._died = asyncio.Event()
        self._closing = False
        self.died: str | None = None

        self.classes = Informer(
            name="gatewayclasses", resource=GATEWAY_CLASSES, api=api, trim=class_trim(settings.controller_name), max_objects=limits.max_classes,
            on_change=self._class_changed, timings=timings, metrics=self.metrics, clock=clock, list_slots=self._list_slots,
        )
        self.gateways = [self._gateway_informer(namespace, timings, clock) for namespace in settings.watch_namespaces]
        self.pods = [
            Informer(
                name="pods", resource=PODS.at(watch.namespace), api=api, trim=pod_trim, max_objects=max_pods, on_change=self._pod_changed,
                label_selector=watch.label_selector, metadata_only=True, timings=timings, metrics=self.metrics, clock=clock, list_slots=self._list_slots,
            )
            for watch in pod_watches
        ]
        self.elector = LeaderElector(
            api,
            LeaderConfig(
                settings.namespace, settings.leader.lease_name, identity or make_identity(), float(settings.leader.lease_duration_seconds),
                float(settings.leader.renew_deadline_seconds), float(settings.leader.retry_period_seconds),
            ),
            can_compete=self.informers_synced,
            on_started=self._started_leading,
            on_stopped=self._stopped_leading,
            clock=clock,
            metrics=self.metrics,
        )

    # -- informer callbacks ----------------------------------------------------------------------

    def _gateway_informer(self, namespace: str, timings: Timings, clock: Callable[[], float]) -> Informer:
        return Informer(
            name="gateways", resource=GATEWAYS.at(namespace), api=self.api, trim=gateway_trim(lambda: self.own_classes),
            max_objects=lambda demand: self._share(namespace, demand), retain=self.settings.limits.max_gateways,
            on_change=self._gateway_changed, on_resize=self._rebalance, timings=timings, metrics=self.metrics, clock=clock, list_slots=self._list_slots,
        )

    def _share(self, namespace: str, demand: int) -> int:
        """The slots of the shared own-class Gateway cap that `namespace` may use if it wants `demand`
        (design 9.3: one cap of `max_gateways`; this is how it is divided between the namespaces)."""
        demands = {inf.resource.namespace or "": inf.store.demand for inf in self.gateways}
        demands[namespace] = demand
        return fair_shares(demands, self.settings.limits.max_gateways)[namespace]

    def _rebalance(self) -> None:
        """A store changed size: take back room that is owed to another namespace, and ask for the
        relist that promotes an overflowing Gateway into room that has become free."""
        for informer in self.gateways:
            informer.settle()

    def _class_changed(self, key: ObjectKey) -> None:
        own = frozenset(name for _, name in self.classes.store.keys())
        changed = own != self.own_classes
        self.own_classes = own
        self._enqueue(("GatewayClass", "", key[1]))
        for informer in self.gateways:
            if changed:
                informer.request_relist()  # objects of a class that just became ours were dropped as foreign
            for gw_key, gateway in informer.store.objects.items():
                if gateway["spec"]["gatewayClassName"] == key[1]:
                    self._enqueue(("Gateway", gw_key[0], gw_key[1]))

    def _gateway_changed(self, key: ObjectKey) -> None:
        self._enqueue(("Gateway", key[0], key[1]))

    def _pod_changed(self, key: ObjectKey) -> None:
        self._enqueue(("Pod", key[0], key[1]))

    def _enqueue(self, key: QueueKey) -> None:
        """A standby queues nothing: no worker would take the keys, and the key of a deleted object
        would sit there for good. The takeover seeds the queue from the stores, which are current."""
        if self._leading:
            self.queue.add(key)

    # -- state -----------------------------------------------------------------------------------

    def informers(self) -> list[Informer]:
        return [self.classes, *self.gateways, *self.pods]

    def informers_synced(self) -> bool:
        return all(informer.synced for informer in self.informers())

    def all_keys(self) -> list[QueueKey]:
        keys: list[QueueKey] = [("GatewayClass", "", name) for _, name in self.classes.store.keys()]
        keys += [("Gateway", ns, name) for informer in self.gateways for ns, name in informer.store.keys()]
        keys += [("Gateway", ns, name) for informer in self.gateways for ns, name in informer.store.overflow]  # the reconcile reports `limit exceeded` on these
        keys += [("Pod", ns, name) for informer in self.pods for ns, name in informer.store.keys()]
        return keys

    async def readiness_reasons(self) -> list[str]:
        reasons: set[str] = set()
        for informer in self.informers():
            state = informer.failure
            if state in ("crd_missing", "crd_version_unsupported"):
                reasons.add(f"crd_missing:{informer.name}" if state == "crd_missing" else state)
            elif state in ("api_unreachable", "rbac_denied", "unauthorized"):
                reasons.add(state)
            elif not informer.synced and not (informer.ever_synced and informer.unsynced_for() <= READY_RELIST_GRACE_SECONDS):
                reasons.add("informers_not_synced")  # never synced, or relisting for longer than the grace
            if informer.overflow and informer.name == "pods":
                reasons.add("informer_overflow")
        if self.elector.failure == "lease_missing":
            reasons.add("lease_missing")
        elif self.elector.failure == "api_unreachable":
            reasons.add("api_unreachable")
        if self.service is not None:
            reasons.update(await self.service.readiness_reasons())
        return sorted(reasons)

    def render_metrics(self) -> str:
        m = self.metrics
        for resource in ("gatewayclasses", "gateways", "pods"):
            group = [i for i in self.informers() if i.name == resource]
            m.informer_synced.set(1 if group and all(i.synced for i in group) else 0, resource=resource)
            m.informer_objects.set(sum(len(i.store) for i in group), resource=resource)
            m.informer_overflow.set(sum(i.store.overflow_count for i in group), resource=resource)
        m.foreign_gateways.set(sum(i.store.foreign for i in self.gateways))
        return m.render()

    # -- leader scope ----------------------------------------------------------------------------

    async def _started_leading(self) -> None:
        if self.service is not None:
            await self.service.started()  # the ledger is read before the first key is queued
        self._leading = True
        for key in self.all_keys():
            self.queue.add(key)
        for number in range(self.settings.queue.workers):
            worker = asyncio.create_task(run_worker(self.queue, self._reconcile, self._reconcile_failed))
            self._leader_tasks.append(self._supervised(worker, f"worker-{number}"))
        resync = asyncio.create_task(resync_loop(self.all_keys, self.queue, interval=float(self.settings.queue.resync_seconds)))
        self._leader_tasks.append(self._supervised(resync, "resync"))

    async def _stopped_leading(self) -> None:
        self._leading = False  # first: nothing is queued from here on
        tasks, self._leader_tasks = self._leader_tasks, []
        try:
            try:
                if self.service is not None:
                    await self.service.stopped()  # streams are closed and queued snapshots dropped before anything else
            finally:
                for task in tasks:
                    task.cancel()
            for task in tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise  # this task was cancelled too (the elector runs this hook): let it end
                except Exception:
                    pass  # a worker that failed is already reported by its supervisor
        finally:
            self.queue.clear()  # a replica that leads again starts from `all_keys()`, not from stale keys

    async def _reconcile(self, key: QueueKey) -> None:
        started = time.monotonic()
        await self.reconciler(key)
        elapsed = time.monotonic() - started
        self.metrics.reconcile_seconds.observe(elapsed)
        log("reconcile", kind=key[0], namespace=key[1], name=key[2], result="ok", duration_ms=int(elapsed * 1000))

    def _reconcile_failed(self, key: QueueKey, error: BaseException) -> None:
        if not (isinstance(error, Retry) and error.counted):  # a retry the reconciler counted under its own reason is not an exception too
            self.metrics.reconcile_errors.inc(reason="exception")
        log("reconcile", level="error", kind=key[0], namespace=key[1], name=key[2], result="error", reason=type(error).__name__)

    # -- process ---------------------------------------------------------------------------------

    def _supervised(self, task: asyncio.Task[None], name: str) -> asyncio.Task[None]:
        """Every long-running task is watched: one that ends without being cancelled stops the process."""
        task.add_done_callback(lambda done, name=name: self._task_ended(done, name))
        return task

    def _task_ended(self, task: asyncio.Task[None], name: str) -> None:
        if task.cancelled() or self._closing:
            return
        error = task.exception()
        log("task_died", level="error", name=name, reason=type(error).__name__ if error is not None else "returned")
        self.died = self.died or name
        self._died.set()

    async def _run_gateways(self, informer: Informer) -> None:
        while not self.classes.synced:  # a Gateway is dropped as foreign until its class is known
            await asyncio.sleep(SYNC_POLL_SECONDS)
        await informer.run()

    async def start_health(self) -> None:
        try:
            self._health = await health.start(self.settings.health_host, self.settings.health_port, self.readiness_reasons, self.render_metrics)
        except OSError as error:
            raise ListenUnavailable(f"{self.settings.health_host}:{self.settings.health_port}") from error

    @property
    def health_port(self) -> int:
        assert self._health is not None
        return int(self._health.sockets[0].getsockname()[1])

    async def _abandon(self) -> None:
        """Closes the health server and the API client."""
        if self._health is not None:
            self._health.close()
            await self._health.wait_closed()
        await self.api.aclose()

    async def run(self, stop: asyncio.Event) -> None:
        """Runs until `stop` is set, then shuts down: leader work stops, the Lease is released, the
        informers and the health server end."""
        if self._health is None:
            await self.start_health()
        if self.service is not None:
            try:
                await self.service.open()
            except BaseException:
                await self._abandon()  # nothing runs yet: close what was opened and let the error end the process
                raise
        log("controller_started", version=__version__, installation=self.settings.installation)
        tasks = [self._supervised(asyncio.create_task(self.classes.run()), "informer-gatewayclasses")]
        tasks += [self._supervised(asyncio.create_task(self._run_gateways(i)), f"informer-gateways-{i.resource.namespace}") for i in self.gateways]
        tasks += [self._supervised(asyncio.create_task(i.run()), f"informer-pods-{i.resource.namespace}") for i in self.pods]
        elector_task = self._supervised(asyncio.create_task(self.elector.run()), "elector")
        waiters = [asyncio.create_task(stop.wait()), asyncio.create_task(self._died.wait())]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self._closing = True
            for waiter in waiters:
                waiter.cancel()
            elector_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await elector_task
            if self.service is not None:
                await self.service.close()  # streams end with `shutting_down` while the Lease is still held
            try:
                await asyncio.wait_for(self.elector.release(), RELEASE_TIMEOUT_SECONDS)
            except TimeoutError:
                log("leader_release_failed", reason="timeout")
            await self._stopped_leading()
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            await self._abandon()
            log("controller_stopped")
        if self.died is not None:
            raise TaskDied(self.died)
