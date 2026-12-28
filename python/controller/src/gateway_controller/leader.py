"""Lease-based leader election (K1 design section 8.4).

One `coordination.k8s.io/v1` Lease, pre-created by the manifests: the controller never creates it, so
a missing Lease is `lease_missing`. The rules, each pinned by a test with a fake clock:

* A replica competes only after its informers are synced (`can_compete`).
* A released Lease (empty `holderIdentity`) is taken at once. Any other holder's Lease is taken only
  after this replica has watched the record (holder, `renewTime`, `leaseTransitions`) stay unchanged
  for a full lease duration on its own monotonic clock. `renewTime` is never compared with the wall
  clock, so clock skew between nodes cannot make a candidate take a live Lease.
* The leader renews every retry period. If it cannot renew within the renew deadline (shorter than the
  lease duration) it stops leader work first (`on_stopped`) and becomes a standby, before any
  candidate can take the Lease. A request that hangs is cut at that deadline, and the age of a
  renewal counts from the moment the request was sent, so a slow answer cannot eat the margin
  between the renew deadline and the lease duration. A Lease that names another holder ends
  leadership at once. The deadline is looked at once per step and a step can start up to 1.2 retry
  periods late, so the settings must satisfy deadline + 1.2 x retry < lease duration (the config
  parser refuses anything else); only then does the work stop before the Lease can be taken.
* If `on_started` raises, this replica is not the leader: the work it started is stopped, the Lease
  is released, and the error goes on to the caller (the controller exits and the kubelet restarts it).
* On shutdown the leader stops its work, then clears `holderIdentity`, so a standby leads within one
  retry period instead of one lease duration. A crash does not release.
* Every write carries the Lease's `resourceVersion`; a 409 means somebody else wrote and is not leadership.
"""

from __future__ import annotations

import asyncio
import os
import random
import socket
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from gateway_controller.kube import LEASES, ApiError, ApiUnavailable, Conflict, Forbidden, KubeApi, NotFound
from gateway_controller.logs import log
from gateway_controller.metrics import ControllerMetrics


@dataclass(frozen=True)
class LeaderConfig:
    namespace: str
    name: str
    identity: str
    lease_duration: float = 15.0
    renew_deadline: float = 10.0
    retry_period: float = 2.0


def make_identity(environ: Mapping[str, str] | None = None) -> str:
    """The pod name plus a random suffix, so a restarted pod with the same name is a new holder."""
    env = os.environ if environ is None else environ
    base = env.get("POD_NAME") or socket.gethostname() or "controller"
    return f"{base}_{uuid.uuid4().hex[:8]}"


def micro_time(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


Hook = Callable[[], Awaitable[None]]


async def _noop() -> None:
    return None


class LeaderElector:
    def __init__(
        self,
        api: KubeApi,
        config: LeaderConfig,
        *,
        can_compete: Callable[[], bool] = lambda: True,
        on_started: Hook = _noop,
        on_stopped: Hook = _noop,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        metrics: ControllerMetrics | None = None,
    ) -> None:
        self.api = api
        self.config = config
        self.can_compete = can_compete
        self.on_started = on_started
        self.on_stopped = on_stopped
        self.clock = clock
        self.wall = wall
        self.sleep = sleep
        self.rng = rng or random.Random()
        self.metrics = metrics
        self.failure: str | None = None  # lease_missing, api_unreachable
        self._leading = False
        self._last_renew: float | None = None
        self._observed: tuple[Any, Any, Any] | None = None
        self._observed_at = 0.0
        self._usurped = False

    # -- state read by the rest of the controller ------------------------------------------------

    @property
    def is_leader(self) -> bool:
        """True only while the last successful renewal is younger than the renew deadline."""
        return self._leading and self.lease_age() < self.config.renew_deadline

    def lease_age(self) -> float:
        """Seconds since this replica last acquired or renewed the Lease; infinite if never."""
        return float("inf") if self._last_renew is None else self.clock() - self._last_renew

    # -- loop ------------------------------------------------------------------------------------

    async def run(self) -> None:
        while True:
            await self.step()
            await self.sleep(self.config.retry_period * (1 + self.rng.uniform(0, 0.2)))

    async def step(self) -> None:
        """One iteration: compete, or renew."""
        if not self._leading:
            if not self.can_compete():
                self.failure = None  # nothing was asked of the API this round: an older failure says nothing now
                return
            if await self._try(acquire=True):
                self._leading = True
                self._set_gauge(1)
                log("leader_acquired", holder=self.config.identity)
                try:
                    await self.on_started()
                except Exception:
                    await self._stop_leading("start_failed")  # never stay marked as leader with no work running
                    await self._clear_holder()
                    raise
            return
        self._usurped = False
        remaining = self.config.renew_deadline - self.lease_age()
        renewed = False
        if remaining > 0:
            try:
                renewed = await asyncio.wait_for(self._try(acquire=False), remaining)
            except TimeoutError:
                self.failure = "api_unreachable"
        if renewed:
            return
        if self._usurped:
            await self._stop_leading("lease_held_by_another")
        elif self.lease_age() >= self.config.renew_deadline:
            await self._stop_leading("renew_deadline")

    async def _stop_leading(self, reason: str) -> None:
        self._leading = False
        self._set_gauge(0)
        log("leader_lost", reason=reason)
        await self.on_stopped()

    async def release(self) -> None:
        """Shutdown: stop leader work, then clear `holderIdentity` so a standby leads at once."""
        was_leading = self._leading
        if was_leading:
            await self._stop_leading("shutdown")
        if not was_leading or self._last_renew is None:
            return
        await self._clear_holder()

    async def _clear_holder(self) -> None:
        """Clears `holderIdentity` if this replica still holds the Lease, so a standby leads at once."""
        try:
            lease = await self.api.get(LEASES.at(self.config.namespace), self.config.name)
            spec = lease.setdefault("spec", {})
            if spec.get("holderIdentity") != self.config.identity:
                return
            spec["holderIdentity"] = ""
            spec["leaseDurationSeconds"] = 1
            spec["renewTime"] = micro_time(self.wall())
            await self.api.update(LEASES.at(self.config.namespace), self.config.name, lease)
        except Exception:  # noqa: BLE001 - shutdown must finish, whatever the Lease answered
            log("leader_release_failed")
            return
        if self.metrics is not None:
            self.metrics.leader_releases.inc()
        log("leader_released", holder=self.config.identity)

    # -- one acquire or renew attempt ------------------------------------------------------------

    async def _try(self, *, acquire: bool) -> bool:
        resource = LEASES.at(self.config.namespace)
        sent_at = self.clock()  # a renewal is as old as the request that made it, not as the answer
        try:
            lease = await self.api.get(resource, self.config.name)
        except (NotFound, Forbidden):
            self.failure = "lease_missing"
            return False
        except (ApiError, ApiUnavailable):
            self.failure = "api_unreachable"
            return False
        spec = lease.setdefault("spec", {})
        holder = spec.get("holderIdentity") or ""
        record = (holder, spec.get("renewTime"), spec.get("leaseTransitions", 0))
        now = self.clock()
        if record != self._observed:
            self._observed, self._observed_at = record, now
        me = self.config.identity
        if holder == me:
            spec["renewTime"] = micro_time(self.wall())
            spec["leaseDurationSeconds"] = int(self.config.lease_duration)
        elif not acquire:
            self._usurped = True  # we believed we led, but somebody else holds the Lease
            return False
        elif holder == "":
            self._take(spec)  # released: no waiting
        else:
            duration = spec.get("leaseDurationSeconds") or self.config.lease_duration
            if now - self._observed_at < duration:
                self.failure = None
                return False
            self._take(spec)
        try:
            written = await self.api.update(resource, self.config.name, lease)
        except Conflict:
            return False
        except (NotFound, Forbidden):
            self.failure = "lease_missing"
            return False
        except (ApiError, ApiUnavailable):
            self.failure = "api_unreachable"
            return False
        self.failure = None
        written_spec = written.get("spec", {})
        self._observed = (written_spec.get("holderIdentity"), written_spec.get("renewTime"), written_spec.get("leaseTransitions", 0))
        self._observed_at = now
        self._last_renew = sent_at
        return True

    def _take(self, spec: dict[str, Any]) -> None:
        stamp = micro_time(self.wall())
        spec["holderIdentity"] = self.config.identity
        spec["leaseDurationSeconds"] = int(self.config.lease_duration)
        spec["acquireTime"] = stamp
        spec["renewTime"] = stamp
        spec["leaseTransitions"] = int(spec.get("leaseTransitions") or 0) + 1

    def _set_gauge(self, value: int) -> None:
        if self.metrics is not None:
            self.metrics.leader.set(value)
