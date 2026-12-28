"""Leader election: the Lease rules, with a fake clock and a skewed `renewTime`, and against the fake server."""

from __future__ import annotations

import asyncio
import copy
import random
import time
from pathlib import Path
from typing import Any

import pytest
from fake_kube import FakeKube

from gateway_controller.kube import KubeClient, LEASES, ApiUnavailable, Conflict, NotFound, Resource, TokenSource
from gateway_controller.leader import LeaderConfig, LeaderElector, make_identity, micro_time
from gateway_controller.metrics import ControllerMetrics

LEASE_PATH = "/apis/coordination.k8s.io/v1/leases"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class LeaseApi:
    """An in-memory Lease with resourceVersion compare-and-swap and error injection."""

    def __init__(self, spec: dict[str, Any] | None = None) -> None:
        self.lease: dict[str, Any] | None = {"metadata": {"name": "l", "namespace": "ns", "resourceVersion": "1"}, "spec": spec or {}}
        self.rv = 1
        self.down = False
        self.hang = False  # a request that is sent and never answered
        self.delay = 0.0  # seconds every request takes before it is answered
        self.calls: list[str] = []

    async def _latency(self) -> None:
        if self.hang:
            await asyncio.sleep(3600)
        if self.delay:
            await asyncio.sleep(self.delay)

    async def get(self, resource: Resource, name: str) -> dict[str, Any]:
        self.calls.append("get")
        await self._latency()
        if self.down:
            raise ApiUnavailable("connect")
        if self.lease is None:
            raise NotFound(404, "NotFound")
        return copy.deepcopy(self.lease)

    async def update(self, resource: Resource, name: str, obj: dict[str, Any]) -> dict[str, Any]:
        self.calls.append("update")
        await self._latency()
        if self.down:
            raise ApiUnavailable("connect")
        assert self.lease is not None
        if obj["metadata"]["resourceVersion"] != self.lease["metadata"]["resourceVersion"]:
            raise Conflict(409, "Conflict")
        self.rv += 1
        self.lease = copy.deepcopy(obj)
        self.lease["metadata"]["resourceVersion"] = str(self.rv)
        return copy.deepcopy(self.lease)

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the elector must not call {name}")  # no create, patch or delete


def config(identity: str = "me") -> LeaderConfig:
    return LeaderConfig("ns", "l", identity, lease_duration=15, renew_deadline=10, retry_period=2)


class Rig:
    def __init__(self, api: LeaseApi, clock: Clock, identity: str = "me", can_compete: bool = True, fail_start: bool = False, settings: LeaderConfig | None = None) -> None:
        self.events: list[str] = []
        self.compete = can_compete

        async def started() -> None:
            self.events.append("started")
            if fail_start:
                raise RuntimeError("the ledger cannot be read")

        async def stopped() -> None:
            self.events.append("stopped")

        self.metrics = ControllerMetrics("t")
        self.elector = LeaderElector(api, settings or config(identity), can_compete=lambda: self.compete, on_started=started, on_stopped=stopped, clock=clock, wall=lambda: 1_800_000_000.0, metrics=self.metrics)  # type: ignore[arg-type]


def test_a_free_lease_is_taken_at_once_and_the_hooks_run_in_order() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        rig = Rig(api, clock)
        await rig.elector.step()
        assert rig.elector.is_leader and rig.events == ["started"]
        spec = api.lease["spec"]  # type: ignore[index]
        assert spec["holderIdentity"] == "me" and spec["leaseTransitions"] == 1 and spec["leaseDurationSeconds"] == 15
        assert spec["renewTime"] == micro_time(1_800_000_000.0) and spec["renewTime"].endswith("Z")
        assert "gateway_controller_leader 1" in rig.metrics.render()
        clock.now += 2
        await rig.elector.step()  # a renewal
        assert rig.events == ["started"] and api.lease["spec"]["leaseTransitions"] == 1  # type: ignore[index]

    asyncio.run(main())


def test_a_missing_lease_is_reported_and_never_created() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        api.lease = None
        rig = Rig(api, clock)
        await rig.elector.step()
        assert not rig.elector.is_leader and rig.elector.failure == "lease_missing"
        assert api.calls == ["get"]  # LeaseApi raises on any other verb

    asyncio.run(main())


def test_a_candidate_waits_a_full_duration_of_its_own_monotonic_clock_whatever_renew_time_says() -> None:
    async def main() -> None:
        for skew in ("2020-01-01T00:00:00.000000Z", "2099-01-01T00:00:00.000000Z"):  # far past and far future
            api = LeaseApi({"holderIdentity": "other", "renewTime": skew, "leaseDurationSeconds": 15, "leaseTransitions": 4})
            clock = Clock()
            rig = Rig(api, clock)
            await rig.elector.step()  # first sight of the record
            assert not rig.elector.is_leader
            clock.now += 14.9
            await rig.elector.step()
            assert not rig.elector.is_leader
            clock.now += 0.2
            await rig.elector.step()
            assert rig.elector.is_leader
            assert api.lease["spec"]["leaseTransitions"] == 5 and api.lease["spec"]["holderIdentity"] == "me"  # type: ignore[index]

    asyncio.run(main())


def test_a_holder_that_keeps_renewing_is_never_taken_over() -> None:
    async def main() -> None:
        api = LeaseApi({"holderIdentity": "other", "renewTime": "t0", "leaseDurationSeconds": 15, "leaseTransitions": 1})
        clock = Clock()
        rig = Rig(api, clock)
        for tick in range(30):
            api.lease["spec"]["renewTime"] = f"t{tick}"  # type: ignore[index]
            api.lease["metadata"]["resourceVersion"] = str(100 + tick)  # type: ignore[index]
            await rig.elector.step()
            clock.now += 5
        assert not rig.elector.is_leader and rig.events == []

    asyncio.run(main())


def test_a_released_lease_is_taken_at_once_and_a_candidate_waits_for_synced_informers() -> None:
    async def main() -> None:
        api = LeaseApi({"holderIdentity": "", "leaseDurationSeconds": 1, "leaseTransitions": 2})
        clock = Clock()
        rig = Rig(api, clock, can_compete=False)
        await rig.elector.step()
        assert not rig.elector.is_leader and api.calls == []  # not synced: it does not even read the Lease
        rig.compete = True
        await rig.elector.step()
        assert rig.elector.is_leader

    asyncio.run(main())


def test_a_conflicting_write_is_not_leadership() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        rig = Rig(api, clock)
        original = api.update

        async def racing(resource: Resource, name: str, obj: dict[str, Any]) -> dict[str, Any]:
            api.lease["metadata"]["resourceVersion"] = "999"  # type: ignore[index]  # somebody else wrote first
            return await original(resource, name, obj)

        api.update = racing  # type: ignore[method-assign]
        await rig.elector.step()
        assert not rig.elector.is_leader and rig.events == []

    asyncio.run(main())


def test_failing_renewals_stop_leader_work_at_the_renew_deadline_before_the_lease_can_be_taken() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        rig = Rig(api, clock)
        await rig.elector.step()
        acquired_at = clock.now
        api.down = True
        stopped_at = None
        for _ in range(10):
            clock.now += 2
            await rig.elector.step()
            if rig.events[-1] == "stopped" and stopped_at is None:
                stopped_at = clock.now
        assert stopped_at is not None
        assert 10 <= stopped_at - acquired_at <= 12  # the deadline, not the 15 s duration
        assert stopped_at - acquired_at < 15
        assert not rig.elector.is_leader and rig.events == ["started", "stopped"]
        assert "gateway_controller_leader 0" in rig.metrics.render()
        api.down = False
        await rig.elector.step()  # it may compete again; the Lease still names it, so it renews
        assert rig.elector.is_leader and rig.events == ["started", "stopped", "started"]

    asyncio.run(main())


def test_is_leader_turns_false_when_renewals_stall_even_before_the_loop_notices() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        rig = Rig(api, clock)
        await rig.elector.step()
        clock.now += 9.9
        assert rig.elector.is_leader
        clock.now += 0.2
        assert not rig.elector.is_leader  # no step ran: the property alone fences
        assert rig.elector.lease_age() == pytest.approx(10.1)

    asyncio.run(main())


def test_somebody_else_holding_the_lease_ends_leadership() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        rig = Rig(api, clock)
        await rig.elector.step()
        api.lease["spec"]["holderIdentity"] = "usurper"  # type: ignore[index]
        api.lease["metadata"]["resourceVersion"] = "50"  # type: ignore[index]
        for _ in range(8):
            clock.now += 2
            await rig.elector.step()
        assert rig.events == ["started", "stopped"] and not rig.elector.is_leader

    asyncio.run(main())


def test_release_stops_work_first_then_clears_the_holder_and_a_standby_leads_at_once() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        first, second = Rig(api, clock, "first"), Rig(api, clock, "second")
        await first.elector.step()
        await second.elector.step()
        assert first.elector.is_leader and not second.elector.is_leader
        await first.elector.release()
        assert first.events == ["started", "stopped"] and not first.elector.is_leader
        assert api.lease["spec"]["holderIdentity"] == ""  # type: ignore[index]
        assert api.lease["spec"]["leaseTransitions"] == 1
        assert "gateway_controller_leader_releases_total 1" in first.metrics.render()
        clock.now += 2  # one retry period, not a lease duration
        await second.elector.step()
        assert second.elector.is_leader and api.lease["spec"]["leaseTransitions"] == 2  # type: ignore[index]
        await first.elector.release()  # a second release is a no-op
        assert api.lease["spec"]["holderIdentity"] == "second"  # type: ignore[index]

    asyncio.run(main())


def test_release_does_not_clear_a_lease_another_replica_already_holds() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        rig = Rig(api, clock)
        await rig.elector.step()
        api.lease["spec"]["holderIdentity"] = "other"  # type: ignore[index]
        api.lease["metadata"]["resourceVersion"] = "77"  # type: ignore[index]
        await rig.elector.release()
        assert api.lease["spec"]["holderIdentity"] == "other"  # type: ignore[index]

    asyncio.run(main())


def test_a_replica_that_never_led_does_not_touch_the_lease_on_release() -> None:
    async def main() -> None:
        api, clock = LeaseApi({"holderIdentity": "other", "leaseDurationSeconds": 15}), Clock()
        rig = Rig(api, clock)
        await rig.elector.step()
        calls = list(api.calls)
        await rig.elector.release()
        assert api.calls == calls

    asyncio.run(main())


def test_the_identity_is_the_pod_name_plus_a_random_suffix() -> None:
    first = make_identity({"POD_NAME": "controller-abc"})
    second = make_identity({"POD_NAME": "controller-abc"})
    assert first.startswith("controller-abc_") and first != second and len(first) == len("controller-abc_") + 8


def test_two_replicas_against_the_fake_server_elect_one_leader_and_hand_over_on_release(tmp_path: Path) -> None:
    async def main() -> None:
        fake = FakeKube()
        await fake.start()
        token = tmp_path / "t"
        token.write_text("x")
        client = KubeClient(fake.url, TokenSource(token))
        fake.apply(LEASE_PATH, {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "metadata": {"name": "l", "namespace": "ns"}, "spec": {}})
        electors = [LeaderElector(client, config(who), rng=random.Random(1)) for who in ("a", "b")]
        try:
            await asyncio.gather(electors[0].step(), electors[1].step())
            leaders = [e for e in electors if e.is_leader]
            assert len(leaders) == 1  # the loser got a 409 or saw the new holder
            winner, loser = leaders[0], next(e for e in electors if e is not leaders[0])
            await winner.release()
            await loser.step()
            assert loser.is_leader
            lease = fake.get_object(LEASE_PATH, "ns", "l")
            assert lease["spec"]["holderIdentity"] == loser.config.identity and lease["spec"]["leaseTransitions"] == 2
            assert {r.method for r in fake.requests} <= {"GET", "PUT"}
            assert LEASES.collection  # the resource is the one the manifests pre-create
        finally:
            await client.aclose()
            await fake.stop()

    asyncio.run(main())


def test_a_request_that_hangs_is_cut_at_the_renew_deadline_and_ends_leadership() -> None:
    """Without the deadline on the request a hung API server would keep this replica leading past the lease duration."""

    async def main() -> None:
        api = LeaseApi()
        real = LeaderConfig("ns", "l", "me", lease_duration=3.0, renew_deadline=0.5, retry_period=0.1)
        rig = Rig(api, time.monotonic, settings=real)  # type: ignore[arg-type]  # the real clock: the deadline is real time here
        await rig.elector.step()
        assert rig.elector.is_leader
        api.hang = True
        began = time.monotonic()
        await asyncio.wait_for(rig.elector.step(), 10)  # returns at the deadline; a step that waits for the answer would time out here
        assert time.monotonic() - began < 2.0  # a deadline of 0.5 s, four times that on a loaded runner
        assert not rig.elector.is_leader and rig.events == ["started", "stopped"]
        assert rig.elector.failure == "api_unreachable"

    asyncio.run(main())


def test_a_renewal_is_as_old_as_its_request_not_as_its_answer() -> None:
    async def main() -> None:
        api = LeaseApi()
        api.delay = 0.3  # the API server answers slowly (each of the two calls takes 0.3 s)
        real = LeaderConfig("ns", "l", "me", lease_duration=15, renew_deadline=10, retry_period=2)
        rig = Rig(api, time.monotonic, settings=real)  # type: ignore[arg-type]
        await rig.elector.step()
        assert rig.elector.is_leader
        assert rig.elector.lease_age() >= 0.55  # both calls count: the age starts when the first request was sent

    asyncio.run(main())


def test_a_start_hook_that_raises_leaves_no_leader_and_a_released_lease() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        rig = Rig(api, clock, fail_start=True)
        with pytest.raises(RuntimeError):
            await rig.elector.step()
        assert not rig.elector.is_leader and rig.events == ["started", "stopped"]  # the half-started work is stopped
        assert "gateway_controller_leader 0" in rig.metrics.render()
        assert api.lease["spec"]["holderIdentity"] == ""  # type: ignore[index]  # a standby takes over at once

    asyncio.run(main())


def test_a_lease_held_by_another_ends_leadership_at_the_first_look() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        rig = Rig(api, clock)
        await rig.elector.step()
        api.lease["spec"]["holderIdentity"] = "usurper"  # type: ignore[index]
        api.lease["metadata"]["resourceVersion"] = "50"  # type: ignore[index]
        clock.now += 2
        await rig.elector.step()
        assert rig.events == ["started", "stopped"] and not rig.elector.is_leader  # not after the 10 s deadline

    asyncio.run(main())


def test_leader_work_stops_before_the_lease_can_be_taken_for_every_accepted_timing_even_with_the_latest_steps() -> None:
    from gateway_controller.settings import parse_settings

    async def stop_time(duration: int, deadline: int, retry: int) -> float:
        api, clock = LeaseApi(), Clock()
        rig = Rig(api, clock, settings=LeaderConfig("ns", "l", "me", float(duration), float(deadline), float(retry)))
        await rig.elector.step()
        acquired_at = clock.now
        api.down = True
        while rig.events[-1] != "stopped":
            clock.now += retry * 1.2  # every step as late as the jitter allows
            await rig.elector.step()
        return clock.now - acquired_at

    async def main() -> None:
        for duration, deadline, retry in ((15, 10, 2), (15, 12, 2), (30, 20, 5), (5, 3, 1), (60, 50, 8)):
            parse_settings({"cluster_id": "t", "namespace": "ns", "watch_namespaces": ["ns"], "leader": {"lease_duration_seconds": duration, "renew_deadline_seconds": deadline, "retry_period_seconds": retry}})
            assert await stop_time(duration, deadline, retry) < duration, (duration, deadline, retry)
        # The combination the validator now refuses really did outlive the Lease.
        assert await stop_time(15, 14, 10) > 15

    asyncio.run(main())


def test_a_lease_failure_seen_earlier_is_forgotten_while_the_replica_may_not_compete() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        api.lease = None
        rig = Rig(api, clock)
        await rig.elector.step()
        assert rig.elector.failure == "lease_missing"
        rig.compete = False  # an informer lost its sync; the Lease is not asked about
        await rig.elector.step()
        assert rig.elector.failure is None

    asyncio.run(main())


def test_release_ends_cleanly_when_the_lease_answers_something_unexpected() -> None:
    async def main() -> None:
        api, clock = LeaseApi(), Clock()
        rig = Rig(api, clock)
        await rig.elector.step()

        async def broken(resource: Resource, name: str, obj: dict[str, Any]) -> dict[str, Any]:
            raise ValueError("the object has no resourceVersion")

        api.update = broken  # type: ignore[method-assign]
        await rig.elector.release()  # must not raise: shutdown goes on to close the informers and the client
        assert rig.events == ["started", "stopped"]

    asyncio.run(main())
