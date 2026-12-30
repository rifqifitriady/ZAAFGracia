"""The wired controller against the fake API server: readiness, leader scope, shutdown and RBAC."""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import tracemalloc
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fake_kube import FakeKube

from gateway_controller.controller import Controller, ListenUnavailable, ObserveOnly, PodWatch, TaskDied, fair_shares
from gateway_controller.kube import KubeClient, ListPage, Resource, TokenSource, WatchEvent
from gateway_controller.queue import Key
from gateway_controller.settings import parse_settings
from gateway_controller.watch import Timings

GC = "/apis/gateway.networking.k8s.io/v1/gatewayclasses"
GW = "/apis/gateway.networking.k8s.io/v1/gateways"
PODS_C = "/api/v1/pods"
LEASES_C = "/apis/coordination.k8s.io/v1/leases"
OURS = "gateway.example.org/controller"
FAST = Timings(page_size=2, read_deadline_seconds=1.5, relist_interval_seconds=0.05, backoff_base_seconds=0.02, backoff_max_seconds=0.1, discovery_interval_seconds=0.05, healthy_watch_seconds=0.05)

# What the controller may ask the API server for in K1b, written from the design's section 6 and 14 rules.
# Reads of Gateways and Pods are per namespace (no cluster-wide list), classes are cluster scoped, and the
# only write is the Lease. Nothing else: no Secret, no Event, no Namespace, no create, no delete.
ALLOWED = [
    ("GET", r"/apis/gateway\.networking\.k8s\.io/v1/gatewayclasses"),
    ("GET", r"/apis/gateway\.networking\.k8s\.io/v1/namespaces/gateway-system/gateways"),
    ("GET", r"/apis/gateway\.networking\.k8s\.io/v1/namespaces/team-a/gateways"),
    ("GET", r"/api/v1/namespaces/gateway-system/pods"),
    ("GET", r"/apis/coordination\.k8s\.io/v1/namespaces/gateway-system/leases/zaaf-gracia-controller"),
    ("PUT", r"/apis/coordination\.k8s\.io/v1/namespaces/gateway-system/leases/zaaf-gracia-controller"),
    ("GET", r"/apis/gateway\.networking\.k8s\.io"),  # API discovery, readable by every authenticated user
]


def settings_for(**changes: Any) -> Any:
    document: dict[str, Any] = {
        "cluster_id": "test", "namespace": "gateway-system", "watch_namespaces": ["gateway-system", "team-a"],
        "leader": {"lease_duration_seconds": 6, "renew_deadline_seconds": 4, "retry_period_seconds": 1},
        "health": {"address": "127.0.0.1:0"},
        "queue": {"workers": 2, "resync_seconds": 60},
    }
    document.update(changes)
    return parse_settings(document)


def gclass(name: str, controller: str = OURS) -> dict[str, Any]:
    return {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "GatewayClass", "metadata": {"name": name}, "spec": {"controllerName": controller}}


def gateway(name: str, cls: str = "rust-gateway", namespace: str = "gateway-system", created: str = "2026-12-27T10:00:00Z") -> dict[str, Any]:
    return {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "Gateway", "metadata": {"name": name, "namespace": namespace, "uid": f"u-{name}", "creationTimestamp": created}, "spec": {"gatewayClassName": cls, "listeners": [{"name": "http", "port": 80, "protocol": "HTTP"}]}}


def pod(name: str, app: str = "dp") -> dict[str, Any]:
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": "gateway-system", "uid": f"p-{name}", "labels": {"app": app}}, "spec": {}}


def lease() -> dict[str, Any]:
    return {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "metadata": {"name": "zaaf-gracia-controller", "namespace": "gateway-system"}, "spec": {}}


async def until(condition: Callable[[], bool], timeout: float = 20.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


async def http_get(port: int, path: str) -> tuple[int, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"GET {path} HTTP/1.1\r\n\r\n".encode())
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), body


class Running:
    def __init__(self, controller: Controller, task: asyncio.Task[None], stop: asyncio.Event) -> None:
        self.controller, self.task, self.stop = controller, task, stop

    async def ready(self) -> tuple[int, dict[str, Any]]:
        status, body = await http_get(self.controller.health_port, "/health/ready")
        return status, json.loads(body)

    async def shutdown(self) -> None:
        self.stop.set()
        await asyncio.wait_for(self.task, 10)


@asynccontextmanager
async def started(fake: FakeKube, tmp_path: Path, *, identity: str = "replica-1", reconciler: Any = None, pods: bool = True, max_pods: int = 2000, **changes: Any) -> AsyncIterator[Running]:
    token = tmp_path / f"token-{identity}"
    token.write_text("t")
    client = KubeClient(fake.url, TokenSource(token))
    watches = [PodWatch("gateway-system", "app=dp")] if pods else []
    controller = Controller(settings_for(**changes), client, reconciler=reconciler or ObserveOnly(), timings=FAST, identity=identity, pod_watches=watches, max_pods=max_pods)
    await controller.start_health()
    stop = asyncio.Event()
    task = asyncio.create_task(controller.run(stop))
    running = Running(controller, task, stop)
    try:
        yield running
    finally:
        if not task.done():
            await running.shutdown()


async def fixture() -> FakeKube:
    fake = FakeKube()
    await fake.start()
    fake.apply(GC, gclass("rust-gateway"))
    fake.apply(GC, gclass("nginx", controller="nginx.org/ingress"))
    fake.apply(GW, gateway("public"))
    fake.apply(GW, gateway("team", namespace="team-a"))
    fake.apply(GW, gateway("theirs", cls="nginx"))
    fake.apply(PODS_C, pod("dp-0"))
    fake.apply(PODS_C, pod("other-0", app="other"))  # not selected by app=dp: never listed, never stored
    fake.apply(LEASES_C, lease())
    return fake


def test_the_controller_becomes_ready_leads_and_hands_its_own_keys_to_the_reconciler(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        observer = ObserveOnly()
        try:
            async with started(fake, tmp_path, reconciler=observer) as run:
                await until(lambda: run.controller.elector.is_leader)
                await until(lambda: len(observer.seen) >= 4)
                status, body = await run.ready()
                assert (status, body) == (200, {"status": "ready"})
                taken = set(observer.seen)
                assert ("Gateway", "gateway-system", "public") in taken and ("Gateway", "team-a", "team") in taken
                assert ("GatewayClass", "", "rust-gateway") in taken and ("Pod", "gateway-system", "dp-0") in taken
                assert not any(key[2] in ("theirs", "nginx", "other-0") for key in taken)  # another controller's objects, and unselected pods, are never ours
                pod_requests = [r for r in fake.requests if r.path == "/api/v1/namespaces/gateway-system/pods"]
                assert pod_requests and all(r.query.get("labelSelector") == "app=dp" and "PartialObjectMetadata" in r.accept for r in pod_requests)  # selected, and metadata only
                status, text = await http_get(run.controller.health_port, "/metrics")
                metrics = text.decode()
                assert status == 200
                assert "gateway_controller_leader 1" in metrics
                assert 'gateway_controller_informer_objects{resource="gateways"} 2' in metrics
                assert "gateway_controller_foreign_gateways 1" in metrics
                assert 'gateway_controller_informer_synced{resource="pods"} 1' in metrics
                assert "gateway_controller_reconcile_duration_seconds_count" in metrics
                lease_now = fake.get_object(LEASES_C, "gateway-system", "zaaf-gracia-controller")
                assert lease_now["spec"]["holderIdentity"] == "replica-1"
        finally:
            await fake.stop()

    asyncio.run(main())


def test_shutdown_stops_the_workers_and_releases_the_lease(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        try:
            async with started(fake, tmp_path) as run:
                await until(lambda: run.controller.elector.is_leader)
                assert len(run.controller._leader_tasks) == 3  # two workers and the resync
                await run.shutdown()
                assert run.controller._leader_tasks == []
                spec = fake.get_object(LEASES_C, "gateway-system", "zaaf-gracia-controller")["spec"]
                assert spec["holderIdentity"] == "" and spec["leaseTransitions"] == 1
        finally:
            await fake.stop()

    asyncio.run(main())


def test_a_standby_keeps_warm_stores_but_runs_no_workers_and_takes_over_on_release(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        first_seen, second_seen = ObserveOnly(), ObserveOnly()
        try:
            async with started(fake, tmp_path, identity="first", reconciler=first_seen) as first:
                await until(lambda: first.controller.elector.is_leader)
                async with started(fake, tmp_path, identity="second", reconciler=second_seen) as second:
                    await until(lambda: second.controller.informers_synced())
                    assert len(second.controller.gateways[0].store) == 1  # warm
                    status, body = await second.ready()
                    assert status == 200  # readiness describes the process, not leadership
                    assert not second.controller.elector.is_leader and second_seen.seen == [] and second.controller._leader_tasks == []
                    await first.shutdown()
                    await until(lambda: second.controller.elector.is_leader)  # one retry period, not a lease duration
                    await until(lambda: len(second_seen.seen) >= 4)
                    assert fake.get_object(LEASES_C, "gateway-system", "zaaf-gracia-controller")["spec"]["leaseTransitions"] == 2
        finally:
            await fake.stop()

    asyncio.run(main())


def test_a_gateway_whose_class_becomes_ours_is_picked_up_by_a_relist(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        observer = ObserveOnly()
        try:
            async with started(fake, tmp_path, reconciler=observer) as run:
                await until(lambda: run.controller.elector.is_leader and len(observer.seen) >= 4)
                assert ("Gateway", "gateway-system", "theirs") not in observer.seen
                fake.apply(GC, gclass("nginx", controller=OURS))  # the class now names our controller
                await until(lambda: ("Gateway", "gateway-system", "theirs") in observer.seen)
                assert run.controller.own_classes == frozenset({"rust-gateway", "nginx"})
        finally:
            await fake.stop()

    asyncio.run(main())


def test_readiness_names_the_reason_from_a_closed_list(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        fake.objects[LEASES_C].clear()  # no pre-created Lease
        try:
            async with started(fake, tmp_path) as run:
                await until(lambda: run.controller.elector.failure == "lease_missing")
                status, body = await run.ready()
                assert status == 503 and body["reasons"] == ["lease_missing"]
                fake.apply(LEASES_C, lease())
                await until(lambda: run.controller.elector.is_leader)
                assert (await run.ready())[0] == 200
                fake.uninstall("gateways")
                fake.drop_watchers()
                await until(lambda: all(i.failure == "crd_missing" for i in run.controller.gateways))
                await until(lambda: run.controller.classes.synced and all(p.synced for p in run.controller.pods))  # the dropped watches came back
                status, body = await run.ready()
                assert status == 503 and body["reasons"] == ["crd_missing:gateways"]
                fake.install("gateways")
                await until(lambda: run.controller.informers_synced())
                assert (await run.ready())[0] == 200
        finally:
            await fake.stop()

    asyncio.run(main())


def test_the_own_class_gateway_cap_spans_namespaces_and_the_excess_is_counted(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        for index in range(4):
            fake.apply(GW, gateway(f"extra{index}", namespace="team-a"))
        try:
            async with started(fake, tmp_path, limits={"max_gateways": 3}) as run:
                await until(lambda: run.controller.informers_synced())
                stored = sum(len(i.store) for i in run.controller.gateways)
                over = sum(i.store.overflow_count for i in run.controller.gateways)
                assert stored == 3 and stored + over == 6
                assert (await run.ready())[0] == 200  # a Gateway over the cap is not a health problem
        finally:
            await fake.stop()

    asyncio.run(main())


def test_the_pod_overflow_makes_the_controller_not_ready(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        for index in range(1, 4):
            fake.apply(PODS_C, pod(f"dp-{index}"))
        try:
            async with started(fake, tmp_path, max_pods=2) as run:
                await until(lambda: run.controller.informers_synced())
                status, body = await run.ready()
                assert status == 503 and body["reasons"] == ["informer_overflow"]
        finally:
            await fake.stop()

    asyncio.run(main())


def test_every_request_is_inside_the_rbac_the_design_grants(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        try:
            async with started(fake, tmp_path) as run:
                await until(lambda: run.controller.elector.is_leader)
                fake.apply(GW, gateway("late"))
                fake.drop_watchers()
                fake.uninstall("gatewayclasses")
                await until(lambda: any(r.path == "/apis/gateway.networking.k8s.io" for r in fake.requests))  # an informer asks API discovery after a 404
                fake.install("gatewayclasses")
                await run.shutdown()
            assert fake.requests
            for request in fake.requests:
                assert any(request.method == verb and re.fullmatch(pattern, request.path) for verb, pattern in ALLOWED), (request.method, request.path)
            assert not any("secrets" in r.path or "events" in r.path or "namespaces" == r.path.rsplit("/", 1)[-1] for r in fake.requests)
            assert {r.method for r in fake.requests} == {"GET", "PUT"}  # no create, no delete, no PATCH, no status write
            assert not [r for r in fake.requests if r.path == "/apis/gateway.networking.k8s.io/v1/gateways"]  # never cluster wide
            assert {r.authorization for r in fake.requests} == {"Bearer t"}
        finally:
            await fake.stop()

    asyncio.run(main())


def test_a_busy_health_address_is_listen_unavailable(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = blocker.sockets[0].getsockname()[1]
        token = tmp_path / "t"
        token.write_text("t")
        client = KubeClient(fake.url, TokenSource(token))
        try:
            controller = Controller(settings_for(health={"address": f"127.0.0.1:{port}"}), client, timings=FAST)
            try:
                await controller.start_health()
            except ListenUnavailable as error:
                assert str(error) == f"127.0.0.1:{port}"
            else:
                raise AssertionError("expected ListenUnavailable")
        finally:
            blocker.close()
            await client.aclose()
            await fake.stop()

    asyncio.run(main())


def test_a_failing_reconciler_is_retried_with_backoff_and_counted(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        calls: list[Key] = []

        class Flaky:
            async def __call__(self, key: Key) -> None:
                calls.append(key)
                if key == ("Gateway", "gateway-system", "public") and calls.count(key) == 1:
                    raise RuntimeError("boom")

        try:
            async with started(fake, tmp_path, reconciler=Flaky()) as run:
                await until(lambda: run.controller.queue.retries_total == 1)
                assert 'gateway_controller_reconcile_errors_total{reason="exception"} 1' in run.controller.render_metrics()
                assert run.controller.queue.failures(("Gateway", "gateway-system", "public")) == 1
        finally:
            await fake.stop()

    asyncio.run(main())


def test_the_shared_cap_is_divided_by_demand_and_never_by_order() -> None:
    assert fair_shares({"a": 10, "b": 2}, 6) == {"a": 4, "b": 2}  # b is guaranteed its share and uses 2: a borrows the rest
    assert fair_shares({"a": 10, "b": 10}, 6) == {"a": 3, "b": 3}  # both want more: an equal share each
    assert fair_shares({"a": 1, "b": 1}, 6) == {"a": 1, "b": 1}  # nobody gets more than it wants
    assert fair_shares({"a": 5, "b": 4, "c": 1}, 7) == {"a": 3, "b": 3, "c": 1}
    assert fair_shares({"a": 9, "b": 9, "c": 9}, 8) == {"a": 2, "b": 3, "c": 3}  # the odd slots go to the later names, always
    for demands in ({"a": 10, "b": 2, "c": 7}, {"a": 9, "b": 9, "c": 9}):
        outcomes = {tuple(sorted(fair_shares(dict(order), 8).items())) for order in itertools.permutations(demands.items())}
        assert len(outcomes) == 1  # the order the namespaces are listed in changes nothing
        assert all(sum(dict(outcome).values()) <= 8 for outcome in outcomes)


def test_a_namespace_cannot_starve_the_others_and_unused_room_is_borrowed_and_given_back(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        fake.objects[GW].clear()  # a clean slate: the cap of 4 is shared by gateway-system and team-a
        for index in range(6):
            fake.apply(GW, gateway(f"gs{index}", created=f"2026-12-27T10:00:0{index}Z"))
        fake.apply(GW, gateway("ta0", namespace="team-a", created="2026-12-27T11:00:00Z"))
        observer = ObserveOnly()
        try:
            async with started(fake, tmp_path, reconciler=observer, limits={"max_gateways": 4}) as run:
                gs, ta = run.controller.gateways
                await until(lambda: run.controller.informers_synced())
                assert sorted(n for _, n in gs.store.objects) == ["gs0", "gs1", "gs2"] and gs.store.overflow_count == 3  # gs borrows what team-a does not use
                assert sorted(n for _, n in ta.store.objects) == ["ta0"]
                await until(lambda: ("Gateway", "gateway-system", "gs2") in observer.seen)  # this replica leads and has handled the borrowed Gateway once
                for index in range(1, 4):  # team-a asks for its share: it gets two, and gateway-system gives one back at once
                    fake.apply(GW, gateway(f"ta{index}", namespace="team-a", created=f"2026-12-27T11:00:0{index}Z"))
                await until(lambda: len(ta.store) == 2 and len(gs.store) == 2)
                assert sorted(n for _, n in gs.store.objects) == ["gs0", "gs1"] and sorted(n for _, n in ta.store.objects) == ["ta0", "ta1"]
                assert gs.store.overflow_count == 4 and ta.store.overflow_count == 2
                # The give-back: gs2 was served from room that team-a had left unused; it lost its place when team-a took the room back,
                # it is reported as over quota (the overflow count, and its key goes to the reconciler again), and nothing else of gs moved.
                assert ("gateway-system", "gs2") in gs.store.overflow and ("gateway-system", "gs2") not in gs.store.objects
                assert 'gateway_controller_informer_overflow_objects{resource="gateways"} 6' in run.controller.render_metrics()
                await until(lambda: observer.seen.count(("Gateway", "gateway-system", "gs2")) >= 2)  # once at the start, once when it was demoted
                for index in (3, 2, 1):  # team-a shrinks: the room goes back to gateway-system, a relist promotes its overflow
                    fake.remove(GW, "team-a", f"ta{index}")
                await until(lambda: len(gs.store) == 3 and len(ta.store) == 1)
                assert sorted(n for _, n in gs.store.objects) == ["gs0", "gs1", "gs2"]
                fake.remove(GW, "team-a", "ta0")  # a slot freed in one namespace promotes an overflow Gateway of the other
                await until(lambda: len(gs.store) == 4)
                assert sorted(n for _, n in gs.store.objects) == ["gs0", "gs1", "gs2", "gs3"] and gs.store.overflow_count == 2
                assert sum(len(i.store) for i in run.controller.gateways) <= 4
        finally:
            await fake.stop()

    asyncio.run(main())


def test_the_queue_cap_covers_every_key_the_informers_can_report() -> None:
    async def main() -> None:
        settings = settings_for(limits={"max_gateways": 7, "max_classes": 3})  # two watched namespaces
        controller = Controller(settings, None, pod_watches=[PodWatch("a", "x=y"), PodWatch("b", "x=y")], max_pods=11)  # type: ignore[arg-type]
        reportable = 3 + 7 + 2 * 7 + 2 * (11 + 11)  # classes, stored Gateways, the overflow keys of each namespace, the pods of each namespace and their overflow keys
        assert controller.queue.cap == 2 * reportable  # and every one of them may be waiting for its turn twice

    asyncio.run(main())


def test_the_keys_of_overflowing_gateways_are_queued_resynced_and_never_lost_to_a_full_queue(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        fake.objects[GW].clear()
        for index in range(5):
            fake.apply(GW, gateway(f"gs{index}", created=f"2026-12-27T10:00:0{index}Z"))
            fake.apply(GW, gateway(f"ta{index}", namespace="team-a", created=f"2026-12-27T10:00:0{index}Z"))
        try:
            async with started(fake, tmp_path, pods=False, limits={"max_gateways": 2, "max_classes": 1}) as run:
                await until(lambda: run.controller.informers_synced())
                gs, ta = run.controller.gateways
                assert len(gs.store) == 1 and len(ta.store) == 1  # the cap of two, one each
                assert len(gs.store.overflow) == 2 and len(ta.store.overflow) == 2  # the keys of the two oldest Gateways over the cap, in each namespace
                assert run.controller.queue.dropped_total == 0  # 1 class, 2 stored and 4 overflow keys are 7 keys: a queue sized for the stores alone (6) would refuse one
                keys = run.controller.all_keys()
                for informer in (gs, ta):
                    for namespace, name in informer.store.overflow:
                        assert ("Gateway", namespace, name) in keys  # the resync reaches them, so a key that was lost is retried
        finally:
            await fake.stop()

    asyncio.run(main())


def test_a_cancellation_that_arrives_while_the_leader_work_is_stopping_is_not_swallowed() -> None:
    async def main() -> None:
        controller = Controller(settings_for(), None)  # type: ignore[arg-type]
        stopped = asyncio.Event()

        async def slow_worker() -> None:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await stopped.wait()  # takes its time to stop
                raise

        controller._leader_tasks.append(asyncio.create_task(slow_worker()))
        await asyncio.sleep(0)
        stopping = asyncio.create_task(controller._stopped_leading())  # the elector runs this hook, so this task is the elector
        await asyncio.sleep(0.05)
        stopping.cancel()  # the process is shutting down and cancels the elector while it steps down
        stopped.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stopping, 2)  # swallowed, the elector would live on and shutdown would wait for it

    asyncio.run(main())


class HeavyApi:
    """A KubeApi that makes every list page on demand: one own-class GatewayClass and, in each namespace,
    `own` Gateways of 64 listeners with 240-character host names and four certificate references each."""

    def __init__(self, own: int) -> None:
        self.own = own

    def gateway(self, namespace: str, index: int) -> dict[str, Any]:
        listeners = [
            {
                "name": f"l{number}", "port": 443, "protocol": "HTTPS", "hostname": f"{namespace}-{index}-{number}-".ljust(240, "h"),
                "tls": {"mode": "Terminate", "certificateRefs": [{"kind": "Secret", "name": f"{namespace}-{index}-{number}-{ref}", "namespace": namespace} for ref in range(4)]},
            }
            for number in range(64)
        ]
        meta = {"name": f"g{index}", "namespace": namespace, "uid": f"u-{namespace}-{index}", "creationTimestamp": f"2026-12-27T10:{index // 60:02d}:{index % 60:02d}Z"}
        return {"metadata": meta, "spec": {"gatewayClassName": "rust-gateway", "listeners": listeners}}

    async def list(self, resource: Resource, *, limit: int | None = None, continue_token: str | None = None, label_selector: str | None = None, metadata_only: bool = False) -> ListPage:
        await asyncio.sleep(0)  # a real list waits for the network, so the informers take turns
        if resource.plural == "gatewayclasses":
            return ListPage([gclass("rust-gateway")], "1", None)
        start = int(continue_token or 0)
        end = min(start + (limit or self.own), self.own)
        items = [self.gateway(resource.namespace or "", index) for index in range(start, end)]
        return ListPage(items, "1", str(end) if end < self.own else None)

    async def watch(self, resource: Resource, **kwargs: Any) -> AsyncIterator[WatchEvent]:
        await asyncio.Event().wait()  # a quiet watch that never ends
        yield  # type: ignore[misc]

    async def group_versions(self, group: str) -> list[str] | None:
        return None


def test_four_namespaces_that_relist_together_stay_within_a_bounded_amount_of_memory() -> None:
    """Four namespaces of 400 heavy Gateways each (a cap of 100) relist together. Keeping a trimmed object for
    every remembered entry and letting the four informers list at the same time peaked at about 98 MiB
    here (`tracemalloc`, development machine); either limit alone leaves it above 40 MiB; both together
    are about 31 MiB."""

    async def main() -> None:
        settings = settings_for(watch_namespaces=["a", "b", "c", "d"], limits={"max_gateways": 100})
        controller = Controller(settings, HeavyApi(own=400), timings=Timings(page_size=50, relist_interval_seconds=0.0))
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            tasks = [asyncio.create_task(controller.classes.run())] + [asyncio.create_task(controller._run_gateways(inf)) for inf in controller.gateways]
            await until(lambda: controller.informers_synced(), timeout=60)
            peak = tracemalloc.get_traced_memory()[1]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            tracemalloc.stop()
        stored = [len(inf.store) for inf in controller.gateways]
        assert sum(stored) == 100 and all(inf.store.demand == 400 for inf in controller.gateways)  # the cap is shared; nothing was lost on the way
        assert peak < 36 * 1024 * 1024, f"four relists held {peak / 1024 / 1024:.0f} MiB"

    asyncio.run(main())


def test_a_dead_informer_ends_the_process_with_an_error_and_releases_the_lease(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def main() -> None:
        fake = await fixture()
        try:
            async with started(fake, tmp_path) as run:
                await until(lambda: run.controller.elector.is_leader)

                def boom(key: Any) -> None:
                    raise RuntimeError("a bug in a callback")

                run.controller.gateways[0].on_change = boom
                fake.apply(GW, gateway("late"))  # the callback runs in the informer's task and kills it
                with pytest.raises(TaskDied, match="informer-gateways-gateway-system"):
                    await asyncio.wait_for(run.task, 10)
                assert not run.controller.elector.is_leader and run.controller._leader_tasks == []
                assert fake.get_object(LEASES_C, "gateway-system", "zaaf-gracia-controller")["spec"]["holderIdentity"] == ""  # a standby takes over at once
        finally:
            await fake.stop()
        assert '"event":"task_died"' in capsys.readouterr().err

    asyncio.run(main())


def test_a_start_hook_that_fails_ends_the_process_and_leaves_no_leader(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        try:
            async with started(fake, tmp_path) as run:
                async def boom() -> None:
                    raise RuntimeError("the ledger cannot be read")

                run.controller.elector.on_started = boom
                with pytest.raises(TaskDied, match="elector"):
                    await asyncio.wait_for(run.task, 10)
                assert not run.controller.elector.is_leader
                assert fake.get_object(LEASES_C, "gateway-system", "zaaf-gracia-controller")["spec"]["holderIdentity"] == ""
        finally:
            await fake.stop()

    asyncio.run(main())


def test_a_dead_worker_ends_the_process(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        try:
            async with started(fake, tmp_path) as run:
                async def boom() -> Any:
                    raise RuntimeError("a bug in the queue")

                run.controller.queue.get = boom  # type: ignore[method-assign]  # the workers start on the next leadership and die at once
                with pytest.raises(TaskDied, match="worker-"):
                    await asyncio.wait_for(run.task, 10)
        finally:
            await fake.stop()

    asyncio.run(main())


class Ticker:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_a_routine_relist_does_not_flip_readiness_but_a_long_one_or_a_never_synced_informer_does() -> None:
    async def main() -> None:
        clock = Ticker()
        controller = Controller(settings_for(), None, clock=clock)  # type: ignore[arg-type]
        assert await controller.readiness_reasons() == ["informers_not_synced"]  # nothing listed yet
        for informer in controller.informers():
            informer._set_synced(True)
        assert await controller.readiness_reasons() == []
        controller.gateways[0]._set_synced(False)  # a 410 and a relist
        clock.now += 14
        assert await controller.readiness_reasons() == []  # a quick relist does not flip it
        clock.now += 2
        assert await controller.readiness_reasons() == ["informers_not_synced"]  # but one that takes long does
        controller.gateways[0]._set_synced(True)
        controller.gateways[0]._set_synced(False)
        controller.gateways[0].failure = "api_unreachable"  # a failure is reported at once
        assert await controller.readiness_reasons() == ["api_unreachable"]

    asyncio.run(main())


def test_a_standby_queues_nothing_however_much_churn_it_sees(tmp_path: Path) -> None:
    async def main() -> None:
        fake = await fixture()
        try:
            async with started(fake, tmp_path, identity="first") as first:
                await until(lambda: first.controller.elector.is_leader)
                async with started(fake, tmp_path, identity="second") as second:
                    await until(lambda: second.controller.informers_synced())
                    for number in range(15):  # short-lived Gateways: created, seen, deleted
                        fake.apply(GW, gateway(f"churn-{number}"))
                        fake.remove(GW, "gateway-system", f"churn-{number}")
                    fake.apply(GW, gateway("sentinel"))  # events come in order: once this is stored, the churn before it was handled
                    await until(lambda: ("gateway-system", "sentinel") in second.controller.gateways[0].store.objects)
                    assert not second.controller.elector.is_leader
                    assert second.controller.queue.depth() == 0
                    depth = re.search(r"^gateway_controller_queue_depth (\d+)", second.controller.render_metrics(), re.MULTILINE)
                    assert depth is None or depth.group(1) == "0"  # never set, or set back to 0
        finally:
            await fake.stop()

    asyncio.run(main())


def test_losing_leadership_empties_the_queue_and_the_next_takeover_seeds_every_key() -> None:
    async def main() -> None:
        controller = Controller(settings_for(), None)  # type: ignore[arg-type]
        informer = controller.gateways[0]
        for name in ("a", "b"):
            informer.store.objects[("gateway-system", name)] = {"metadata": {"name": name, "namespace": "gateway-system"}, "spec": {"gatewayClassName": "x"}}
        controller._gateway_changed(("gateway-system", "a"))
        assert controller.queue.depth() == 0  # not leading: nothing is queued

        await controller._started_leading()
        assert controller.queue.depth() == 2  # the seed: everything the standby saw
        controller._gateway_changed(("gateway-system", "gone"))  # the key of an object that was deleted meanwhile
        assert controller.queue.depth() == 3
        await controller._stopped_leading()
        assert controller.queue.depth() == 0 and "gateway_controller_queue_depth 0" in controller.metrics.render()
        controller._gateway_changed(("gateway-system", "a"))
        assert controller.queue.depth() == 0  # a standby again

        await controller._started_leading()  # regained: it starts from all_keys(), not from stale keys
        assert sorted(controller.queue._ready) == [("Gateway", "gateway-system", "a"), ("Gateway", "gateway-system", "b")]
        await controller._stopped_leading()

    asyncio.run(main())
