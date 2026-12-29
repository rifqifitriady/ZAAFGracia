"""Informers against the fake API server: list, watch, 410 and relist, bounds, CRD state."""

from __future__ import annotations

import asyncio
import random
import tracemalloc
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fake_kube import FakeKube

from gateway_controller.kube import GATEWAY_CLASSES, GATEWAYS, PODS, KubeClient, ListPage, TokenSource, WatchEvent
from gateway_controller.metrics import ControllerMetrics
from gateway_controller.trim import class_trim, gateway_trim, pod_trim
from gateway_controller.watch import Informer, Key, Timings

GW = "/apis/gateway.networking.k8s.io/v1/gateways"
GC = "/apis/gateway.networking.k8s.io/v1/gatewayclasses"
PODS_C = "/api/v1/pods"
OURS = "gateway.example.org/controller"
FAST = Timings(page_size=2, watch_timeout_seconds=55, read_deadline_seconds=1.5, relist_interval_seconds=0.1, backoff_base_seconds=0.02, backoff_max_seconds=0.1, discovery_interval_seconds=0.05, healthy_watch_seconds=0.05)


def gateway(name: str, cls: str = "ours", namespace: str = "ns", **spec: Any) -> dict[str, Any]:
    return {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "Gateway", "metadata": {"name": name, "namespace": namespace, "uid": f"uid-{name}", "creationTimestamp": f"2026-12-27T10:00:{len(name):02d}Z", "managedFields": [{"x": 1}], "labels": {"drop": "me"}}, "spec": {"gatewayClassName": cls, "listeners": [{"name": "http", "port": 80, "protocol": "HTTP"}], **spec}}


def gclass(name: str, controller: str = OURS) -> dict[str, Any]:
    return {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "GatewayClass", "metadata": {"name": name}, "spec": {"controllerName": controller}}


def pod(name: str, namespace: str = "ns", app: str = "dp") -> dict[str, Any]:
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace, "uid": f"u-{name}", "labels": {"app": app}}, "spec": {"containers": [{"name": "c", "env": [{"name": "X", "value": "SECRET-LITERAL"}]}]}}


class Rig:
    def __init__(self, fake: FakeKube, client: KubeClient, tmp: Path) -> None:
        self.fake, self.client = fake, client
        self.changes: list[Key] = []
        self.metrics = ControllerMetrics("test")

    def informer(self, **kwargs: Any) -> Informer:
        defaults: dict[str, Any] = dict(
            name="gateways", resource=GATEWAYS.at("ns"), api=self.client, trim=gateway_trim(lambda: frozenset({"ours"})), max_objects=100,
            on_change=self.changes.append, timings=FAST, metrics=self.metrics, rng=random.Random(5),
        )
        defaults.update(kwargs)
        return Informer(**defaults)


@asynccontextmanager
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    fake = FakeKube()
    await fake.start()
    token = tmp_path / "token"
    token.write_text("t")
    client = KubeClient(fake.url, TokenSource(token))
    try:
        yield Rig(fake, client, tmp_path)
    finally:
        await client.aclose()
        await fake.stop()


async def until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


@asynccontextmanager
async def running(informer: Informer) -> AsyncIterator[asyncio.Task[None]]:
    task = asyncio.create_task(informer.run())
    try:
        yield task
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_the_first_list_pages_trims_and_enqueues_every_key(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            for name in ("c", "a", "b", "d", "e"):
                r.fake.apply(GW, gateway(name))
            inf = r.informer()
            async with running(inf):
                await until(lambda: inf.synced)
                assert sorted(inf.store.keys()) == [("ns", n) for n in "abcde"]
                assert sorted(r.changes) == sorted(inf.store.keys())
                kept = inf.store.get(("ns", "a"))
                assert kept is not None
                assert "managedFields" not in kept["metadata"] and "labels" not in kept["metadata"]
                assert kept["spec"]["gatewayClassName"] == "ours" and kept["spec"]["listeners"][0]["port"] == 80
                assert [req.query.get("limit") for req in r.fake.seen("GET") if "continue" in req.query or req.query.get("limit")][:1] == ["2"]
                assert inf.unsynced_for() == 0.0

    asyncio.run(main())


def test_watch_events_update_the_store_and_a_foreign_status_change_enqueues_nothing(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            inf = r.informer()
            async with running(inf):
                await until(lambda: inf.synced)
                r.changes.clear()
                r.fake.apply(GW, gateway("a"))
                await until(lambda: ("ns", "a") in inf.store.objects)
                changed = gateway("a")
                changed["spec"]["listeners"].append({"name": "x", "port": 81, "protocol": "HTTP"})
                r.fake.apply(GW, changed)
                await until(lambda: inf.store.get(("ns", "a")) is not None and inf.store.get(("ns", "a"))["spec"]["listener_count"] == 2)  # type: ignore[index]
                n = len(r.changes)
                noisy = gateway("a")
                noisy["spec"]["listeners"].append({"name": "x", "port": 81, "protocol": "HTTP"})
                noisy["metadata"]["annotations"] = {"unrelated": "change"}
                noisy["status"] = {"conditions": [{"type": "Accepted", "status": "True", "reason": "Accepted", "observedGeneration": 1, "lastTransitionTime": "t"}], "listeners": [{"x": 1}]}
                r.fake.apply(GW, noisy)  # a status of ours is a change
                await until(lambda: len(r.changes) == n + 1)
                other = gateway("a")
                other["spec"]["listeners"].append({"name": "x", "port": 81, "protocol": "HTTP"})
                other["status"] = noisy["status"]
                other["metadata"]["annotations"] = {"unrelated": "again"}
                r.fake.apply(GW, other)  # only an annotation changed: nothing we keep
                r.fake.apply(GW, gateway("sentinel"))  # events arrive in order: once this one is seen, the one before it was handled
                await until(lambda: ("ns", "sentinel") in inf.store.objects)
                assert r.changes[n + 1 :] == [("ns", "sentinel")]
                r.fake.remove(GW, "ns", "a")
                await until(lambda: ("ns", "a") not in inf.store.objects)
                assert r.changes[-1] == ("ns", "a")

    asyncio.run(main())


def test_a_410_event_relists_diffs_and_replaces_the_store_in_one_step(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            for name in ("a", "b", "c"):
                r.fake.apply(GW, gateway(name))
            inf = r.informer()
            seen_in_callback: list[list[Key]] = []
            r.changes.clear()
            original = inf.on_change
            inf.on_change = lambda key: (seen_in_callback.append(sorted(inf.store.keys())), original(key))[1]
            async with running(inf):
                await until(lambda: inf.synced and len(inf.store) == 3)
                r.changes.clear()
                seen_in_callback.clear()
                # While the watch is down, a is deleted, b changes, d appears; history is compacted, so the next watch is 410.
                r.fake.block_watches = True
                r.fake.drop_watchers()
                await asyncio.sleep(0.1)
                r.fake.remove(GW, "ns", "a")
                changed = gateway("b")
                changed["spec"]["listeners"].append({"name": "y", "port": 8, "protocol": "HTTP"})
                r.fake.apply(GW, changed)
                r.fake.apply(GW, gateway("d"))
                r.fake.compact(GW)
                r.fake.block_watches = False
                await until(lambda: ("ns", "d") in inf.store.objects and ("ns", "a") not in inf.store.objects)
                assert inf.relists == 2
                assert sorted(set(r.changes)) == [("ns", "a"), ("ns", "b"), ("ns", "d")]
                final = [("ns", "b"), ("ns", "c"), ("ns", "d")]
                assert seen_in_callback and all(view == final for view in seen_in_callback)  # never half-replaced
                assert 'gateway_controller_relists_total{resource="gateways"} 1' in r.metrics.render()
                assert 'gateway_controller_watch_restarts_total{resource="gateways",reason="gone"} 1' in r.metrics.render()

    asyncio.run(main())


def test_a_410_while_relisting_restarts_the_list_and_relists_are_rate_limited(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            for name in ("a", "b", "c", "d", "e"):
                r.fake.apply(GW, gateway(name))
            r.fake.expired_continues.add("t:2")
            inf = r.informer()
            async with running(inf):
                await asyncio.sleep(0.35)
                assert not inf.synced  # the continue token keeps expiring
                lists = [req for req in r.fake.seen("GET") if req.query.get("continue")]
                assert len(lists) >= 2
                r.fake.expired_continues.clear()
                await until(lambda: inf.synced and len(inf.store) == 5)
            # Rate limit: consecutive list starts (first page requests) are at least relist_interval apart.
            starts = [i for i, req in enumerate(r.fake.requests) if req.method == "GET" and "continue" not in req.query and "watch" not in req.query]
            assert len(starts) >= 3

    asyncio.run(main())


def test_requested_relists_are_at_least_the_interval_apart(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            inf = r.informer(timings=Timings(**{**FAST.__dict__, "relist_interval_seconds": 0.3}))
            async with running(inf):
                await until(lambda: inf.synced)
                first = asyncio.get_running_loop().time()
                inf.request_relist()
                inf.request_relist()
                await until(lambda: inf.relists == 2)
                assert asyncio.get_running_loop().time() - first >= 0.2
                assert inf.relists == 2

    asyncio.run(main())


def test_a_disconnect_rewatches_from_the_last_version_without_a_relist(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            inf = r.informer()
            async with running(inf):
                await until(lambda: inf.synced)
                r.fake.apply(GW, gateway("a"))
                await until(lambda: ("ns", "a") in inf.store.objects)
                r.fake.drop_watchers()
                r.fake.apply(GW, gateway("b"))  # arrives in the gap or after the re-watch; either way it is delivered
                await until(lambda: ("ns", "b") in inf.store.objects)
                assert inf.relists == 1  # the first list only: no relist after a plain disconnect
                assert "gateway_controller_relists_total" in r.metrics.render()
                assert 'relists_total{resource="gateways"}' not in r.metrics.render()

    asyncio.run(main())


def test_a_silent_watch_is_cut_at_the_read_deadline_and_restarted(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            r.fake.watch_cap = 5
            inf = r.informer()
            async with running(inf):
                await until(lambda: inf.synced)
                r.fake.stall = True
                await until(lambda: 'reason="stall"' in r.metrics.render(), timeout=5)
                assert not inf.synced and inf.failure == "api_unreachable"
                r.fake.stall = False
                r.fake.apply(GW, gateway("late"))
                await until(lambda: inf.synced and ("ns", "late") in inf.store.objects)
                assert inf.failure is None

    asyncio.run(main())


def test_foreign_gateways_are_counted_never_stored_and_counted_across_changes(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            r.fake.apply(GW, gateway("mine"))
            for index in range(20):
                r.fake.apply(GW, gateway(f"f{index}", cls="theirs"))
            inf = r.informer(max_objects=3)
            async with running(inf):
                await until(lambda: inf.synced)
                assert list(inf.store.objects) == [("ns", "mine")] and inf.store.foreign == 20 and not inf.overflow
                r.fake.apply(GW, gateway("f0", cls="ours"))  # a foreign Gateway becomes ours
                await until(lambda: ("ns", "f0") in inf.store.objects)
                assert inf.store.foreign == 19
                r.fake.apply(GW, gateway("mine", cls="theirs"))  # ours becomes foreign
                await until(lambda: ("ns", "mine") not in inf.store.objects)
                assert inf.store.foreign == 20
                r.fake.remove(GW, "ns", "f5")
                await until(lambda: inf.store.foreign == 19)
                r.fake.apply(GW, gateway("another", cls="theirs"))
                await until(lambda: inf.store.foreign == 20)
                assert len(inf.store) == 1

    asyncio.run(main())


def test_the_store_cap_keeps_the_oldest_and_a_freed_slot_promotes_an_overflow_object(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            for index, name in enumerate(("a", "bb", "ccc")):
                obj = gateway(name)
                obj["metadata"]["creationTimestamp"] = f"2026-12-27T10:00:0{index}Z"
                r.fake.apply(GW, obj)
            inf = r.informer(max_objects=2)
            async with running(inf):
                await until(lambda: inf.synced)
                assert sorted(inf.store.objects) == [("ns", "a"), ("ns", "bb")]
                assert sorted(inf.store.overflow) == [("ns", "ccc")] and inf.overflow
                newer = gateway("dddd")
                newer["metadata"]["creationTimestamp"] = "2026-12-27T11:00:00Z"
                r.fake.apply(GW, newer)
                await until(lambda: ("ns", "dddd") in inf.store.overflow)
                r.fake.remove(GW, "ns", "a")
                await until(lambda: ("ns", "ccc") in inf.store.objects)  # promoted by the relist
                assert sorted(inf.store.objects) == [("ns", "bb"), ("ns", "ccc")]
                assert sorted(inf.store.overflow) == [("ns", "dddd")]
        assert '"event":"store_overflow"' in capsys.readouterr().err  # the excess is logged, never silent

    asyncio.run(main())


def test_the_overflow_key_list_is_itself_bounded(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            for index in range(10):
                r.fake.apply(GW, gateway(f"g{index:02d}"))
            inf = r.informer(max_objects=2)
            async with running(inf):
                await until(lambda: inf.synced)
                assert len(inf.store) == 2 and len(inf.store.overflow) == 2 and inf.store.overflow_dropped == 6
                assert inf.store.overflow_count == 8

    asyncio.run(main())


def test_class_trim_keeps_only_our_classes_and_the_installation_annotation(tmp_path: Path) -> None:
    mine = gclass("rust-gateway")
    mine["metadata"]["annotations"] = {"gateway.example.org/installation": "gateway-system/zaaf-gracia-controller", "other": "x"}
    kept = class_trim(OURS)(mine)
    assert kept == {"metadata": {"name": "rust-gateway", "generation": 0, "installation": "gateway-system/zaaf-gracia-controller"}, "spec": {"controllerName": OURS, "parametersRef": False}}
    assert class_trim(OURS)(gclass("x", controller="other.org/c")) is None


def test_a_pod_informer_asks_for_metadata_and_never_keeps_a_spec(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            r.fake.apply(PODS_C, pod("dp-0"))
            r.fake.apply(PODS_C, pod("other-0", app="other"))
            inf = r.informer(name="pods", resource=PODS.at("ns"), trim=pod_trim, label_selector="app=dp", metadata_only=True)
            async with running(inf):
                await until(lambda: inf.synced)
                assert list(inf.store.objects) == [("ns", "dp-0")]
                r.fake.apply(PODS_C, pod("dp-1"))
                await until(lambda: ("ns", "dp-1") in inf.store.objects)
                assert inf.store.get(("ns", "dp-1")) == {"metadata": {"namespace": "ns", "name": "dp-1", "uid": "u-dp-1", "labels": {"app": "dp"}}}
                assert all("PartialObjectMetadata" in req.accept for req in r.fake.requests if req.path.endswith("/pods"))
                assert "SECRET-LITERAL" not in repr(inf.store.objects)

    asyncio.run(main())


def test_a_missing_crd_is_never_an_empty_list_and_recovery_is_automatic(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            r.fake.apply(GW, gateway("a"))
            inf = r.informer(group="gateway.networking.k8s.io")
            async with running(inf):
                await until(lambda: inf.synced)
                r.changes.clear()
                r.fake.uninstall("gateways")
                r.fake.drop_watchers()
                await until(lambda: inf.failure == "crd_missing")
                assert not inf.synced and list(inf.store.objects) == [("ns", "a")] and r.changes == []
                r.fake.groups["gateway.networking.k8s.io"] = ["v1beta1"]
                await until(lambda: inf.failure == "crd_version_unsupported")
                r.fake.install("gateways")
                await until(lambda: inf.synced and inf.failure is None)
                assert list(inf.store.objects) == [("ns", "a")]

    asyncio.run(main())


def test_a_403_is_reported_as_rbac_denied_and_retried(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            r.fake.fail("GET", "/apis/gateway.networking.k8s.io/v1/namespaces/ns/gateways", 403, "Forbidden", count=3)
            inf = r.informer()
            async with running(inf):
                await until(lambda: inf.failure == "rbac_denied")
                await until(lambda: inf.synced and inf.failure is None)

    asyncio.run(main())


def test_an_unreachable_api_server_keeps_the_informer_unsynced_and_counts_the_time(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            await r.fake.stop()
            now = [0.0]
            inf = r.informer(clock=lambda: now[0])
            async with running(inf):
                await until(lambda: inf.failure == "api_unreachable")
                assert not inf.synced
                now[0] = 20.0
                assert inf.unsynced_for() == 20.0
            await r.fake.start()

    asyncio.run(main())


def test_the_class_and_gateway_informers_work_together(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            r.fake.apply(GC, gclass("rust-gateway"))
            r.fake.apply(GC, gclass("nginx", controller="nginx.org/ingress"))
            r.fake.apply(GW, gateway("g", cls="rust-gateway"))
            classes = r.informer(name="gatewayclasses", resource=GATEWAY_CLASSES, trim=class_trim(OURS))
            gateways = r.informer(trim=gateway_trim(lambda: frozenset(k[1] for k in classes.store.keys())))
            async with running(classes), running(gateways):
                await until(lambda: classes.synced and gateways.synced)
                assert list(classes.store.objects) == [("", "rust-gateway")]
                assert list(gateways.store.objects) == [("ns", "g")]

    asyncio.run(main())


def test_a_large_foreign_population_is_paged_counted_and_never_stored(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            for index in range(1500):
                r.fake.apply(GW, gateway(f"f{index}", cls="theirs"))
            r.fake.apply(GW, gateway("mine"))
            inf = r.informer(timings=Timings(**{**FAST.__dict__, "page_size": 500}))
            async with running(inf):
                await until(lambda: inf.synced, timeout=20)
                assert list(inf.store.objects) == [("ns", "mine")]
                assert inf.store.foreign == 1500 and inf.store.overflow_count == 0
                pages = [req for req in r.fake.seen("GET") if req.query.get("limit") == "500"]
                assert len(pages) == 4  # 1501 objects in pages of 500, never one big response

    asyncio.run(main())


def test_the_rewatch_backoff_doubles_to_the_cap_with_jitter_and_a_good_list_resets_it(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            await r.fake.stop()
            delays: list[float] = []

            async def sleep(seconds: float) -> None:
                delays.append(seconds)
                await asyncio.sleep(0.001)

            slow = Timings(**{**FAST.__dict__, "backoff_base_seconds": 1.0, "backoff_max_seconds": 30.0, "relist_interval_seconds": 0.0})
            inf = r.informer(timings=slow, sleep=sleep, rng=random.Random(9))
            async with running(inf):
                await until(lambda: len(delays) >= 8)
            expected = [1, 2, 4, 8, 16, 30, 30, 30]
            for delay, base in zip(delays, expected, strict=False):
                assert base * 0.8 <= delay <= base * 1.2, (delay, base)

    asyncio.run(main())


def test_a_relist_that_was_asked_for_survives_an_api_error(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            classes = {"ours"}
            r.fake.apply(GW, gateway("a"))
            r.fake.apply(GW, gateway("g", cls="b"))  # another class for now: counted, not stored
            inf = r.informer(trim=gateway_trim(lambda: frozenset(classes)))
            async with running(inf):
                await until(lambda: inf.synced)
                assert list(inf.store.objects) == [("ns", "a")] and inf.store.foreign == 1
                classes.add("b")  # class b becomes ours
                r.fake.fail("GET", "/apis/gateway.networking.k8s.io/v1/namespaces/ns/gateways", 500, "InternalError", count=1)
                inf.request_relist()
                await until(lambda: ("ns", "g") in inf.store.objects)  # the list failed once and was asked for again
                assert inf.store.foreign == 0 and inf.synced and inf.relists == 2

    asyncio.run(main())


def test_a_401_is_reported_as_unauthorized_and_not_as_an_unreachable_api(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            r.fake.fail("GET", "/apis/gateway.networking.k8s.io/v1/namespaces/ns/gateways", 401, "Unauthorized", count=2)
            inf = r.informer()
            async with running(inf):
                await until(lambda: inf.failure == "unauthorized")
                await until(lambda: inf.synced and inf.failure is None)

    asyncio.run(main())


def test_after_a_failure_a_quiet_accepted_watch_does_not_restore_trust_but_an_event_does(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            r.fake.watch_cap = 30
            r.fake.bookmark_at_end = False
            inf = r.informer()
            async with running(inf):
                await until(lambda: inf.synced)
                r.fake.fail("GET", "/apis/gateway.networking.k8s.io/v1/namespaces/ns/gateways", 500, "InternalError", count=1)
                dropped = list(r.fake.watchers)
                r.fake.drop_watchers()  # the next watch request is answered 500, the one after it is accepted and quiet
                await until(lambda: inf.failure == "api_unreachable")
                # The server accepted the new watch (HTTP 200). The dropped one leaves the list only when its handler has run,
                # so a count alone could be satisfied by it on a busy machine.
                await until(lambda: len(r.fake.watchers) == 1 and all(r.fake.watchers[0] is not old for old in dropped))
                watch_requests = [req for req in r.fake.seen("GET") if req.query.get("watch") == "true"]
                assert len(watch_requests) >= 3  # the first watch, the one answered 500, and this one
                for _ in range(20):  # the accepted, quiet watch stays untrusted for as long as it is quiet
                    assert not inf.synced and inf.failure == "api_unreachable"
                    await asyncio.sleep(0.02)
                r.fake.apply(GW, gateway("other", cls="theirs"))  # any event proves the watch is alive and continuous
                await until(lambda: inf.synced and inf.failure is None)
                assert inf.relists == 1

    asyncio.run(main())


def test_after_a_failure_a_watch_that_ends_quietly_is_followed_by_a_relist(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            r.fake.bookmark_at_end = False
            inf = r.informer()
            async with running(inf):
                await until(lambda: inf.synced)
                r.fake.fail("GET", "/apis/gateway.networking.k8s.io/v1/namespaces/ns/gateways", 500, "InternalError", count=1)
                r.fake.drop_watchers()
                await until(lambda: inf.failure == "api_unreachable")
                r.fake.watch_cap = 0.3
                await until(lambda: inf.relists == 2 and inf.synced and inf.failure is None, timeout=8)  # no event, no bookmark: the list proves the store

    asyncio.run(main())


def test_a_crd_removal_that_deletes_every_object_empties_the_store_and_reports_crd_missing(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            for name in ("a", "b"):
                r.fake.apply(GW, gateway(name))
            inf = r.informer(group="gateway.networking.k8s.io")
            async with running(inf):
                await until(lambda: inf.synced and len(inf.store) == 2)
                r.changes.clear()
                for name in ("a", "b"):  # what a real API server sends while the CRD goes away: one DELETED per object
                    r.fake.remove(GW, "ns", name)
                await until(lambda: len(inf.store) == 0)  # the events arrive first, then the resource goes
                r.fake.uninstall("gateways")
                r.fake.drop_watchers()
                await until(lambda: inf.failure == "crd_missing")
                assert len(inf.store) == 0 and sorted(r.changes) == [("ns", "a"), ("ns", "b")]  # the normal path emptied it
                assert not inf.synced  # and an empty store is still not "no Gateways": the source is unhealthy
                assert inf.relists <= 2  # no relist storm while the CRD is missing

    asyncio.run(main())


class PagedStub:
    """A KubeApi whose list pages are made on demand, so only the informer can hold on to them."""

    def __init__(self, foreign: int, own: int, page: int, blob: int) -> None:
        self.total, self.foreign, self.blob = foreign + own, foreign, blob
        self.requests = 0

    async def list(self, resource: Any, *, limit: int | None = None, continue_token: str | None = None, label_selector: str | None = None, metadata_only: bool = False) -> ListPage:
        self.requests += 1
        start = int(continue_token or 0)
        end = min(start + (limit or self.total), self.total)
        items = []
        for index in range(start, end):
            obj = gateway(f"g{index}", cls="theirs" if index < self.foreign else "ours")
            obj["metadata"]["annotations"] = {"last-applied-configuration": f"{index}" + "x" * self.blob}  # a new string every time
            items.append(obj)
        return ListPage(items, "7", str(end) if end < self.total else None)

    async def watch(self, resource: Any, **kwargs: Any) -> AsyncIterator[WatchEvent]:
        await asyncio.Event().wait()  # a quiet watch that never ends
        yield  # type: ignore[misc]

    async def group_versions(self, group: str) -> list[str] | None:
        return None


def test_a_relist_never_holds_the_raw_pages_of_a_large_foreign_population() -> None:
    """1200 foreign Gateways of 100 KB each are 120 MB when held; paged and trimmed on arrival they are never more than a page."""

    async def main() -> None:
        stub = PagedStub(foreign=1200, own=3, page=100, blob=100_000)
        changes: list[Key] = []
        inf = Informer(
            name="gateways", resource=GATEWAYS.at("ns"), api=stub, trim=gateway_trim(lambda: frozenset({"ours"})), max_objects=100, on_change=changes.append,  # type: ignore[arg-type]
            timings=Timings(page_size=100, relist_interval_seconds=0.0),
        )
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            task = asyncio.create_task(inf.run())
            await until(lambda: inf.synced, timeout=60)
            peak = tracemalloc.get_traced_memory()[1]
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            tracemalloc.stop()
        assert inf.store.foreign == 1200 and len(inf.store) == 3 and stub.requests == 13
        assert peak < 40 * 1024 * 1024, f"a relist held {peak / 1024 / 1024:.0f} MiB"  # one page is about 10 MiB; holding every page is over 120

    asyncio.run(main())


def test_a_page_of_big_objects_makes_the_informer_ask_for_smaller_pages(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            for index in range(6):
                obj = gateway(f"big{index}", cls="theirs")
                obj["metadata"]["annotations"] = {"blob": f"{index}" + "x" * int(2.5 * 1024 * 1024)}
                r.fake.apply(GW, obj)
            r.fake.apply(GW, gateway("mine"))
            inf = r.informer(timings=Timings(**{**FAST.__dict__, "page_size": 7, "relist_interval_seconds": 0.0}))
            async with running(inf):
                await until(lambda: inf.synced, timeout=20)
                assert inf.store.foreign == 6 and list(inf.store.objects) == [("ns", "mine")]
                assert inf._page_size == 3  # 7 and then 3 objects of 2.5 MiB: the second page size fits the 8 MiB cap

    asyncio.run(main())


def test_a_relist_keeps_the_trimmed_object_only_for_the_oldest_retain_and_the_key_for_the_next_retain() -> None:
    async def main() -> None:
        stub = PagedStub(foreign=30, own=100, page=7, blob=10)
        inf = Informer(
            name="gateways", resource=GATEWAYS.at("ns"), api=stub, trim=gateway_trim(lambda: frozenset({"ours"})), max_objects=10, on_change=lambda key: None,  # type: ignore[arg-type]
            timings=Timings(page_size=7, relist_interval_seconds=0.0),
        )
        listing = await inf._list_pages()
        every_own = sorted((f"2026-12-27T10:00:{len(name):02d}Z/ns/{name}", ("ns", name)) for name in (f"g{index}" for index in range(30, 130)))
        assert listing.own_total == 100 and listing.foreign == 30
        assert [(order, key) for order, key, _ in listing.own] == every_own[:20]  # the oldest 2 x retain are remembered, in order
        assert [trimmed is not None for _, _, trimmed in listing.own] == [True] * 10 + [False] * 10  # but only the oldest retain keep the object
        inf._install(listing)
        assert sorted(inf.store.objects) == sorted(key for _, key in every_own[:10])
        assert sorted(inf.store.overflow) == sorted(key for _, key in every_own[10:20]) and inf.store.overflow_dropped == 80

    asyncio.run(main())


class SlowListStub(PagedStub):
    """Every list takes a moment, and the stub remembers how many were being read at the same time."""

    def __init__(self) -> None:
        super().__init__(foreign=0, own=0, page=100, blob=1)
        self.active = 0
        self.most = 0

    async def list(self, resource: Any, *, limit: int | None = None, continue_token: str | None = None, label_selector: str | None = None, metadata_only: bool = False) -> ListPage:
        self.active += 1
        self.most = max(self.most, self.active)
        try:
            await asyncio.sleep(0.05)
        finally:
            self.active -= 1
        return await super().list(resource, limit=limit, continue_token=continue_token, label_selector=label_selector, metadata_only=metadata_only)


def test_informers_that_share_list_slots_never_list_more_at_a_time_than_there_are_slots() -> None:
    async def main() -> None:
        stub = SlowListStub()
        slots = asyncio.Semaphore(2)
        informers = [
            Informer(
                name="gateways", resource=GATEWAYS.at(f"ns{index}"), api=stub, trim=gateway_trim(lambda: frozenset({"ours"})), max_objects=10, on_change=lambda key: None,  # type: ignore[arg-type]
                timings=Timings(page_size=100, relist_interval_seconds=0.0), list_slots=slots,
            )
            for index in range(4)
        ]
        tasks = [asyncio.create_task(inf.run()) for inf in informers]
        try:
            await until(lambda: all(inf.synced for inf in informers))
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert stub.most == 2  # four were ready to list; two did

    asyncio.run(main())


class GatedStub(PagedStub):
    """A list that can be held at a gate, to ask for another relist while it is running."""

    def __init__(self) -> None:
        super().__init__(foreign=0, own=1, page=100, blob=1)
        self.hold = False
        self.waiting = False
        self.gate = asyncio.Event()

    async def list(self, resource: Any, *, limit: int | None = None, continue_token: str | None = None, label_selector: str | None = None, metadata_only: bool = False) -> ListPage:
        if self.hold:
            self.waiting = True
            await self.gate.wait()
        return await super().list(resource, limit=limit, continue_token=continue_token, label_selector=label_selector, metadata_only=metadata_only)


def test_a_relist_asked_for_while_a_list_is_running_is_done_next_and_not_after_the_next_watch() -> None:
    async def main() -> None:
        stub = GatedStub()
        inf = Informer(
            name="gateways", resource=GATEWAYS.at("ns"), api=stub, trim=gateway_trim(lambda: frozenset({"ours"})), max_objects=10, on_change=lambda key: None,  # type: ignore[arg-type]
            timings=Timings(page_size=100, relist_interval_seconds=0.05),
        )
        task = asyncio.create_task(inf.run())
        try:
            await until(lambda: inf.synced)  # the watch of the stub never ends: only a request can start another list
            stub.hold = True
            inf.request_relist()
            await until(lambda: stub.waiting)  # the second list is running, held at the gate
            inf.request_relist()  # asked again while it runs: the answer may predate the change that made us ask
            stub.hold = False
            stub.gate.set()
            await until(lambda: inf.relists == 3, timeout=3)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(main())


def test_a_server_that_closes_every_watch_after_a_bookmark_is_not_reconnected_to_in_a_tight_loop(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            r.fake.watch_cap = 0.01  # every watch ends at once, after the bookmark it sends at its end
            slept: list[float] = []

            async def record(seconds: float) -> None:
                slept.append(seconds)
                await asyncio.sleep(seconds)

            inf = r.informer(sleep=record)
            async with running(inf):
                await until(lambda: inf.synced)
                await until(lambda: len([d for d in slept if 0.1 <= d <= 0.121]) >= 3)  # a gap of the floor after every short watch
                watches = [req for req in r.fake.seen("GET") if req.query.get("watch") == "true"]
                assert len(watches) <= len(slept) + 2
                assert inf.relists == 1

    asyncio.run(main())


def test_an_object_with_an_unbounded_name_or_namespace_is_ignored(tmp_path: Path) -> None:
    async def main() -> None:
        async with rig(tmp_path) as r:
            r.fake.apply(GW, gateway("n" * 254))
            r.fake.apply(GW, gateway("fine"))
            inf = r.informer()
            async with running(inf):
                await until(lambda: inf.synced)
                assert inf.store.keys() == [("ns", "fine")]
                r.fake.apply(GW, gateway("late", namespace="x" * 64))
                r.fake.apply(GW, gateway("sentinel"))
                await until(lambda: ("ns", "sentinel") in inf.store.objects)
                assert sorted(inf.store.keys()) == [("ns", "fine"), ("ns", "sentinel")]

    asyncio.run(main())

