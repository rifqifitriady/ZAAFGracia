"""The wired service: a controller, the ledger, a real core and a real node stream against the fake API server (K1 design 4.1, 8.1, 11.3, 15)."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import grpc
import pytest
from fake_kube import FakeKube
from pki import Pki
from test_controller import FAST, GC, GW, LEASES_C, PODS_C, http_get, lease, until
from test_distribution import LABELS, Node
from test_failure_modes import CLASSES, GATEWAYS, MINE, NS, raw_class, raw_gateway
from test_ledger import CONFIG_MAPS, NAME as LEDGER_NAME

from gateway_controller import __version__
from gateway_controller.controller import Controller, PodWatch
from gateway_controller.ledger import Entry
from gateway_controller.kube import KubeClient, TokenSource
from gateway_controller.ownership import set_id_for
from gateway_controller.service import Service
from gateway_controller.settings import parse_settings
from gateway_controller.status import ACCEPTED, Cond

SET = set_id_for("test-eu1", NS, "public")

# What the controller may ask the API server for once it distributes (design 14), written from the RBAC table:
# reads of Gateways, classes and pods (per namespace, selected), the named ledger ConfigMap and named TLS Secrets;
# writes of the Lease, the ledger ConfigMap, the class claim and the status subresource. No list or watch of
# Secrets, no create, no delete, no Event, no Namespace.
ALLOWED = [
    ("GET", r"/apis/gateway\.networking\.k8s\.io/v1/gatewayclasses"),
    ("GET", r"/apis/gateway\.networking\.k8s\.io/v1/gatewayclasses/zaaf"),
    ("PATCH", r"/apis/gateway\.networking\.k8s\.io/v1/gatewayclasses/zaaf"),
    ("PATCH", r"/apis/gateway\.networking\.k8s\.io/v1/gatewayclasses/zaaf/status"),
    ("GET", r"/apis/gateway\.networking\.k8s\.io/v1/namespaces/gateway-system/gateways"),
    ("GET", r"/apis/gateway\.networking\.k8s\.io/v1/namespaces/gateway-system/gateways/public"),
    ("PATCH", r"/apis/gateway\.networking\.k8s\.io/v1/namespaces/gateway-system/gateways/public/status"),
    ("GET", r"/api/v1/namespaces/gateway-system/pods"),
    ("GET", r"/api/v1/namespaces/gateway-system/configmaps/zaaf-gracia-ledger"),
    ("PUT", r"/api/v1/namespaces/gateway-system/configmaps/zaaf-gracia-ledger"),
    ("GET", r"/api/v1/namespaces/gateway-system/secrets/public-tls"),
    ("GET", r"/apis/coordination\.k8s\.io/v1/namespaces/gateway-system/leases/zaaf-gracia-controller"),
    ("PUT", r"/apis/coordination\.k8s\.io/v1/namespaces/gateway-system/leases/zaaf-gracia-controller"),
    ("GET", r"/apis/gateway\.networking\.k8s\.io"),
]


def document_for(
    pki: Pki, gatewayd: str, listen: str = "127.0.0.1:0", *, listeners: list[dict[str, str]] | None = None, tls_secrets: list[str] | None = None, **changes: Any
) -> dict[str, Any]:
    cert, key = pki.issue("server", ip="127.0.0.1")
    document: dict[str, Any] = {
        "cluster_id": "test-eu1", "namespace": NS, "watch_namespaces": [NS],
        "leader": {"lease_duration_seconds": 6, "renew_deadline_seconds": 4, "retry_period_seconds": 1},
        "health": {"address": "127.0.0.1:0"},
        "queue": {"workers": 2, "resync_seconds": 60},
        "sets": [{
            "gateway": {"namespace": NS, "name": "public"},
            "data_plane": {"namespace": NS, "statefulset": "public-dp", "pod_labels": LABELS},
            "listeners": listeners or [{"gateway_listener": "http", "address": "0.0.0.0:8080"}],
            "tls_secrets": tls_secrets or [],
        }],
        "distributor": {"listen": {"address": listen}, "certificate_file": str(cert), "private_key_file": str(key), "client_ca_file": str(pki.ca_file)},
        "validator": {"binary": gatewayd},
    }  # fmt: skip
    document.update(changes)
    return document


def settings_for(pki: Pki, gatewayd: str, *, listeners: list[dict[str, str]] | None = None, tls_secrets: list[str] | None = None, **changes: Any) -> Any:
    return parse_settings(document_for(pki, gatewayd, listeners=listeners, tls_secrets=tls_secrets, **changes))


class Replica:
    def __init__(self, controller: Controller, service: Service, task: asyncio.Task[None], stop: asyncio.Event, pki: Pki) -> None:
        self.controller, self.service, self.task, self.stop, self.pki = controller, service, task, stop, pki

    def node(self, node_id: str = "public-dp-0") -> Node:
        return Node(SimpleNamespace(pki=self.pki, core=self.service.core), node_id)  # type: ignore[arg-type]

    async def ready(self) -> tuple[int, dict[str, Any]]:
        import json

        status, body = await http_get(self.controller.health_port, "/health/ready")
        return status, json.loads(body)

    async def shutdown(self) -> None:
        self.stop.set()
        await asyncio.wait_for(self.task, 10)


@asynccontextmanager
async def replica(fake: FakeKube, tmp_path: Path, pki: Pki, gatewayd: str, identity: str = "replica-1", **changes: Any) -> AsyncIterator[Replica]:
    token = tmp_path / f"token-{identity}"
    token.write_text(identity)  # the bearer token names the replica, so a request can be told from another replica's
    client = KubeClient(fake.url, TokenSource(token))
    settings = settings_for(pki, gatewayd, **changes)
    controller = Controller(settings, client, timings=FAST, identity=identity, pod_watches=[PodWatch(*w) for w in settings.pod_watches()], max_pods=settings.limits.max_pods)
    service = Service(controller, settings, client, monitor_seconds=0.05, recheck_seconds=0.2, collect_seconds=0.5, self_check_seconds=0.1)
    await controller.start_health()
    stop = asyncio.Event()
    task = asyncio.create_task(controller.run(stop))
    running = Replica(controller, service, task, stop, pki)
    try:
        yield running
    finally:
        if not task.done():
            await running.shutdown()
        await client.aclose()


async def cluster() -> FakeKube:
    fake = FakeKube()
    await fake.start()
    fake.apply(CLASSES, raw_class(claim=MINE))
    fake.apply(GATEWAYS, raw_gateway())
    fake.apply(PODS_C, {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "public-dp-0", "namespace": NS, "uid": "p0", "labels": LABELS}, "spec": {}})
    fake.apply(LEASES_C, lease())
    fake.apply(CONFIG_MAPS, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": LEDGER_NAME, "namespace": NS}, "data": {}})
    return fake


async def connect(run: Any) -> tuple[Node, Any]:
    """A node that says hello and receives its first snapshot. A real node connects again when the first
    connection attempt fails at the transport, so this does too; any other failure is the test's."""
    for attempt in range(3):
        node = run.node()
        node.hello()
        try:
            return node, await node.snapshot()
        except grpc.aio.AioRpcError as error:
            await node.close()
            if attempt == 2 or error.code() != grpc.StatusCode.UNAVAILABLE or "failed to connect" not in (error.details() or ""):
                raise
    raise AssertionError("unreachable")


async def until_ready(run: Replica) -> None:
    async def ok() -> bool:
        return (await run.ready())[0] == 200

    for _ in range(400):
        if await ok():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"not ready: {await run.ready()}")


def programmed(fake: FakeKube) -> tuple[str, str] | None:
    status = fake.get_object(GATEWAYS, NS, "public").get("status", {})
    for condition in status.get("conditions", []):
        if condition["type"] == "Programmed":
            return condition["status"], condition["reason"]
    return None


def test_a_gateway_goes_from_the_api_server_to_a_node_and_is_programmed_after_its_ack(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin)) as run:
                await until(lambda: run.controller.elector.is_leader)
                await until(lambda: run.service.dist.installed(SET) is not None)  # allocated, written ahead and installed
                assert programmed(fake) is None  # within the grace after a leader change, "not programmed" is not claimed
                node, received = await connect(run)
                assert received.revision.source_id == f"kubernetes:{SET}"
                node.ack(received)
                await until(lambda: programmed(fake) == ("True", "Programmed"))
                status, body = await run.ready()
                assert (status, body) == (200, {"status": "ready"})
                _, text = await http_get(run.controller.health_port, "/metrics")
                assert "gateway_controller_source_healthy 1" in text.decode()
                await node.close()
                for request in fake.requests:
                    assert any(request.method == method and re.fullmatch(path, request.path) for method, path in ALLOWED), f"{request.method} {request.path} is not in the allowed list"
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_a_source_that_turns_unhealthy_closes_the_streams_at_once_and_offers_again_when_it_recovers(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin)) as run:
                await until(lambda: run.controller.elector.is_leader)
                node, first = await connect(run)
                node.ack(first)
                await until(lambda: programmed(fake) == ("True", "Programmed"))
                validator = run.service.validator
                good = validator._binary
                validator._binary = str(tmp_path / "missing-gatewayd")
                await until(lambda: not validator.runnable)  # the tick looks again and finds the program gone
                code, details = await node.end()
                assert (code, details) == (grpc.StatusCode.UNAVAILABLE, "source_unhealthy")
                assert "validator_unavailable" in await run.service.readiness_reasons()
                again = run.node()
                again.hello()
                code, details = await again.end()  # a node that comes back meanwhile is refused too
                assert (code, details) == (grpc.StatusCode.UNAVAILABLE, "source_unhealthy")
                validator._binary = good
                await until(lambda: validator.runnable and run.service.reasons() == [])
                third = run.node()
                third.hello()
                resent = await third.snapshot()  # healthy again: the installed snapshot is offered to the new stream
                assert resent.revision.snapshot_id == first.revision.snapshot_id
                await third.close()
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_readiness_names_a_claimed_class_and_a_missing_ledger(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        fake.apply(CLASSES, raw_class(claim="other-ns/other-lease"))  # another installation holds the claim
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin)) as run:
                await until(lambda: run.controller.elector.is_leader)
                await until(lambda: bool(run.service.reconciler.foreign_classes))
                assert "class_claimed" in await run.service.readiness_reasons()
                status, body = await run.ready()
                assert status == 503 and "class_claimed" in body["reasons"]
                fake.apply(CLASSES, raw_class(claim=MINE))
                fake.objects[CONFIG_MAPS].pop((NS, LEDGER_NAME))  # the ConfigMap an administrator pre-creates is gone
                run.service.ledger.unload()
                await until(lambda: not run.service.ledger.loaded and "ledger_unavailable" in run.service.reasons())
                assert "ledger_unavailable" in await run.service.readiness_reasons()
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_a_second_replica_refuses_nodes_and_takes_over_when_the_first_stops(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin), "first") as first:
                await until(lambda: first.controller.elector.is_leader)
                node, snapshot = await connect(first)
                node.ack(snapshot)
                await until(lambda: programmed(fake) == ("True", "Programmed"))
                async with replica(fake, tmp_path, pki, str(gatewayd_bin), "second") as second:
                    await until(lambda: second.controller.informers_synced())
                    standby = second.node()
                    standby.hello()
                    code, details = await standby.end()
                    assert (code, details) == (grpc.StatusCode.UNAVAILABLE, "not_leader")
                    await first.shutdown()  # a graceful stop closes the streams and releases the Lease
                    code, details = await node.end()
                    assert code == grpc.StatusCode.UNAVAILABLE
                    await until(lambda: second.controller.elector.is_leader)
                    moved, received = await connect(second)  # the node reconnects to the new leader and is offered what the ledger says
                    assert received.revision.generation == 1
                    await moved.close()
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_a_standby_whose_first_check_failed_is_ready_when_the_program_is_back_without_leading(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin), "first") as first:
                await until(lambda: first.controller.elector.is_leader)
                async with replica(fake, tmp_path, pki, str(tmp_path / "missing-gatewayd"), "second") as second:
                    await until(lambda: second.controller.informers_synced())
                    service = second.service
                    assert not service.validator.runnable
                    status, body = await second.ready()
                    assert status == 503 and "validator_unavailable" in body["reasons"]
                    halts: list[str] = []
                    queued: list[Any] = []
                    real_halt = service.dist.halt
                    service.dist.halt = lambda reason: (halts.append(reason), real_halt(reason))[1]  # type: ignore[method-assign,assignment]
                    second.controller.queue.add = queued.append  # type: ignore[method-assign]
                    service.validator._binary = str(gatewayd_bin)  # the program is back
                    await until(lambda: service.validator.runnable)
                    await until(lambda: "validator_unavailable" not in service.reasons())
                    await until_ready(second)
                    assert not second.controller.elector.is_leader and first.controller.elector.is_leader
                    assert halts == [] and queued == [] and service._tasks == [] and not service._was_healthy, "what only a leader does did not run"
                    assert 'gateway_controller_source_unhealthy_reason{reason="validator_unavailable"} 0' in (await http_get(second.controller.health_port, "/metrics"))[1].decode()
        finally:
            await fake.stop()

    asyncio.run(scenario())


def crashing_wrapper(tmp_path: Path, gatewayd: Path) -> tuple[Path, Path]:
    """A wrapper around the real program whose `check` crashes (exit 101, no verdict) while a flag file exists."""
    flag = tmp_path / "crash"
    wrapper = tmp_path / "gatewayd-wrapper"
    wrapper.write_text(f'#!/bin/sh\nif [ "$1" = "check" ] && [ -f "{flag}" ]; then exit 101; fi\nexec "{gatewayd}" "$@"\n')
    wrapper.chmod(0o755)
    return wrapper, flag


@pytest.mark.parametrize("afterwards", ["reverted", "deleted"])
def test_a_check_that_crashed_on_a_new_document_heals_once_the_program_works_although_no_new_document_is_checked(
    tmp_path: Path, gatewayd_bin: Path, afterwards: str
) -> None:
    listeners = [{"gateway_listener": "http", "address": "0.0.0.0:8080"}, {"gateway_listener": "alt", "address": "0.0.0.0:8081"}]
    wrapper, flag = crashing_wrapper(tmp_path, gatewayd_bin)

    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with replica(fake, tmp_path, pki, str(wrapper), listeners=listeners) as run:
                await until(lambda: run.controller.elector.is_leader)
                node, first = await connect(run)
                node.ack(first)
                await until(lambda: programmed(fake) == ("True", "Programmed"))
                flag.touch()  # the next check crashes without a verdict
                fake.apply(GATEWAYS, raw_gateway("public", {"name": "http", "port": 80, "protocol": "HTTP"}, {"name": "alt", "port": 81, "protocol": "HTTP"}))
                await until(lambda: not run.service.validator.runnable)
                assert await node.end() == (grpc.StatusCode.UNAVAILABLE, "source_unhealthy")
                stores = run.service.reconciler._stores
                if afterwards == "reverted":
                    fake.apply(GATEWAYS, raw_gateway())  # back to the document that was checked before: nothing new to check
                    await until(lambda: len((stores.gateway(NS, "public") or {}).get("spec", {}).get("listeners", [])) == 1)
                else:
                    fake.remove(GATEWAYS, NS, "public")
                    await until(lambda: stores.gateway(NS, "public") is None)
                flag.unlink()  # the program works again; from here on no pass of the key has a new document to check
                await until(lambda: run.service.validator.runnable and run.service.reasons() == [])
                await until_ready(run)
                if afterwards == "reverted":
                    again = run.node()
                    again.hello()
                    resent = await again.snapshot()
                    assert resent.revision.payload_sha256 == first.revision.payload_sha256  # the reverted document is served again
                    await again.close()
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_a_standby_whose_program_failed_a_check_is_ready_again_without_leading(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin), "first") as first:
                await until(lambda: first.controller.elector.is_leader)
                async with replica(fake, tmp_path, pki, str(gatewayd_bin), "second") as second:
                    await until(lambda: second.controller.informers_synced())
                    await until_ready(second)
                    service = second.service
                    service.validator._broken_by = "check"  # what a check without a verdict leaves behind, e.g. on a former leader
                    assert not service.validator.runnable
                    await until_ready(second)  # a standby never checks a document, so only the self-check can see that the program works
                    assert service.validator.runnable and not second.controller.elector.is_leader
                    assert "validator_unavailable" not in service.reasons()
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_a_new_term_checks_every_document_again(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with bare(fake, tmp_path, pki, str(gatewayd_bin)) as (_, service):
                service.reconciler._verified[SET] = "a digest accepted in an earlier term"
                await service.started()
                try:
                    assert service.reconciler._verified == {}
                finally:
                    await service.stopped()
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_a_replica_that_stops_leading_no_longer_reports_the_class_claimed(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with bare(fake, tmp_path, pki, str(gatewayd_bin)) as (_, service):
                service.reconciler.foreign_classes.add("zaaf")  # what the leader saw while it led
                assert "class_claimed" in await service.readiness_reasons()
                await service.stopped()
                assert "class_claimed" not in await service.readiness_reasons(), "a standby reconciles no class, so it cannot know"
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_the_info_metric_names_the_version_of_the_check_program(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        expected = subprocess.run([str(gatewayd_bin), "--version"], capture_output=True, text=True, check=True).stdout.strip().removeprefix("gatewayd ")
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin)) as run:
                await until(lambda: run.controller.elector.is_leader)
                info = [line for line in run.controller.render_metrics().splitlines() if line.startswith("gateway_controller_info{")]
                assert info == [f'gateway_controller_info{{version="{__version__}",gatewayd_version="{expected}"}} 1']
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_the_ledger_is_dropped_when_leadership_is_lost_and_read_again_when_it_returns(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin)) as run:
                await until(lambda: run.controller.elector.is_leader)
                await until(lambda: run.service.ledger.loaded)
                await run.service.stopped()  # what the controller calls on losing the Lease
                assert not run.service.ledger.loaded and run.service.dist.installed(SET) is None
                assert run.service.dist.serving() is False
                assert run.service.secrets.loaded() == 0, "no Secret value is kept after the term"
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_nothing_outside_the_configured_namespaces_is_read(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        fake.apply(GC, raw_class("rust-gateway"))
        fake.apply(GW, {**raw_gateway("elsewhere"), "metadata": {"namespace": "other", "name": "elsewhere", "uid": "u-e", "generation": 1}})
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin)) as run:
                await until(lambda: run.controller.elector.is_leader)
                await until(lambda: run.controller.informers_synced())
                assert all("/namespaces/other/" not in request.path for request in fake.requests)
        finally:
            await fake.stop()

    asyncio.run(scenario())


def requests_of(fake: FakeKube, identity: str) -> list[Any]:
    return [request for request in fake.requests if request.authorization == f"Bearer {identity}"]


def test_a_standby_replica_reads_and_patches_no_status(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin), "first") as first:
                await until(lambda: first.controller.elector.is_leader)
                async with replica(fake, tmp_path, pki, str(gatewayd_bin), "second") as second:
                    await until(lambda: second.controller.informers_synced())
                    assert not second.controller.elector.is_leader
                    # What the queue would never ask of a standby, asked of the writer itself: it must refuse on its own.
                    writer = second.service.reconciler._status
                    assert await writer.gateway(NS, "public", 1, {ACCEPTED: Cond("True", "Accepted", "x")}) == "skipped"
                    assert await writer.gateway_class("zaaf", 1, Cond("True", "Accepted", "x")) == "skipped"
                    await second.service.reconciler(("Gateway", NS, "public"))
                    mine = requests_of(fake, "second")
                    status = [r for r in mine if r.path.endswith("/gateways/public") or r.path.endswith("/gateways/public/status") or r.path.endswith("/gatewayclasses/zaaf")]
                    assert status == [] and not [r for r in mine if r.method in ("PATCH", "POST", "DELETE")]
        finally:
            await fake.stop()

    asyncio.run(scenario())


@asynccontextmanager
async def bare(fake: FakeKube, tmp_path: Path, pki: Pki, gatewayd: str) -> AsyncIterator[tuple[Controller, Service]]:
    """A controller and its service that were built and not run: the test calls the hooks itself."""
    token = tmp_path / "token-bare"
    token.write_text("bare")
    client = KubeClient(fake.url, TokenSource(token))
    settings = settings_for(pki, gatewayd)
    controller = Controller(settings, client, timings=FAST, identity="bare", pod_watches=[PodWatch(*w) for w in settings.pod_watches()], max_pods=settings.limits.max_pods)
    service = Service(controller, settings, client, monitor_seconds=0.05, recheck_seconds=0.2, collect_seconds=0.5, self_check_seconds=0.1)
    try:
        yield controller, service
    finally:
        await client.aclose()


def entry_text(generation: int) -> str:
    return Entry(MINE, "test-eu1", NS, "public", "uid-public", 1_800_000_000, generation, "", "", 0, "2026-12-29T10:00:00Z").to_json()


def test_becoming_leader_reads_the_ledger_again_even_when_it_looks_loaded_and_before_any_key_is_queued(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with bare(fake, tmp_path, pki, str(gatewayd_bin)) as (controller, service):
                await service.ledger.load()
                assert service.ledger.loaded and service.ledger.entry(SET) is None
                fake.apply(CONFIG_MAPS, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": LEDGER_NAME, "namespace": NS}, "data": {str(SET): entry_text(3)}})  # an operator fenced it
                seen: list[Any] = []
                real_add = controller.queue.add

                def add(key: Any) -> None:
                    seen.append(service.ledger.entry(SET))  # what the ledger said when the first key was queued
                    real_add(key)

                controller.queue.add = add  # type: ignore[method-assign]
                controller.all_keys = lambda: [("Gateway", NS, "public")]  # type: ignore[method-assign]
                try:
                    await controller._started_leading()
                    assert seen and seen[0] is not None and seen[0].generation == 3
                finally:
                    await controller._stopped_leading()
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_the_ledger_is_collected_only_when_the_classes_and_the_gateways_are_synced(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        fake.apply(CONFIG_MAPS, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": LEDGER_NAME, "namespace": NS}, "data": {str(SET): entry_text(1)}})
        try:
            async with bare(fake, tmp_path, pki, str(gatewayd_bin)) as (controller, service):
                await service.ledger.load()
                service.ledger._may_write = lambda: True  # type: ignore[method-assign]
                service.reasons = lambda: []  # type: ignore[method-assign]  # the source looks healthy; the stores are what is tested
                for informer in controller.informers():
                    informer.synced = True
                puts = lambda: [r for r in fake.requests if r.method == "PUT" and "configmaps" in r.path]  # noqa: E731
                controller.classes.synced = False  # the class store is empty until it syncs: every Gateway would look foreign
                await service._collect_once()
                assert puts() == []
                controller.classes.synced = True
                controller.gateways[0].synced = False
                await service._collect_once()
                assert puts() == []
                controller.gateways[0].synced = True
                controller.pods[0].synced = False  # the pods are not read by what decides which sets are live, so this does not hold the pass back
                await service._collect_once()  # both synced and the stores hold no Gateway of this set: now it is retired
                assert len(puts()) == 1 and service.ledger.entry(SET).retired_at is not None  # type: ignore[union-attr]
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_a_retry_that_the_reconciler_counted_is_not_counted_again_as_an_exception(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        fake.fail("PUT", f"/api/v1/namespaces/{NS}/configmaps/{LEDGER_NAME}", 500, "InternalError", count=1)
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin)) as run:
                await until(lambda: run.controller.elector.is_leader)
                await until(lambda: run.service.dist.installed(SET) is not None)  # the retry after the failed write installed it
                text = run.controller.render_metrics()
                assert 'gateway_controller_reconcile_errors_total{reason="ledger_unavailable"} 1' in text
                assert 'reason="exception"' not in text  # a counter that never moved has no series
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_stopping_halts_the_streams_before_any_task_is_cancelled_and_then_drops_what_the_term_held(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin)) as run:
                await until(lambda: run.controller.elector.is_leader)
                node, received = await connect(run)
                node.ack(received)
                service = run.service
                await until(lambda: service.secrets is not None and service.ledger.loaded and len(service._tasks) == 4)
                at_halt: dict[str, Any] = {}
                real = service.dist.halt

                def spy(code: str) -> None:
                    at_halt.update(code=code, tasks=len(service._tasks), cancelling=[t.cancelling() or t.done() for t in service._tasks], loaded=service.ledger.loaded, installed=service.dist.installed(SET) is not None)
                    real(code)

                service.dist.halt = spy  # type: ignore[method-assign]
                await service.stopped()
                assert at_halt == {"code": "not_leader", "tasks": 4, "cancelling": [False] * 4, "loaded": True, "installed": True}
                assert service._tasks == [] and not service.ledger.loaded and service.dist.installed(SET) is None
                code, details = await node.end()
                assert (code, details) == (grpc.StatusCode.UNAVAILABLE, "not_leader")
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_a_distributor_address_that_cannot_be_bound_ends_the_process_with_exit_3(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin)) as holder:
                await until(lambda: bool(holder.service.core.port))  # listening
                token = tmp_path / "token-process"
                token.write_text("process")
                kube = {"api_server": fake.url, "token_file": str(token), "ca_file": None}
                config = tmp_path / "process.json"
                config.write_text(json.dumps(document_for(pki, str(gatewayd_bin), listen=f"127.0.0.1:{holder.service.core.port}", kube=kube)))
                process = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "gateway_controller", "run", "--config", str(config), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
                )
                _, err = await asyncio.wait_for(process.communicate(), 20)
                assert process.returncode == 3 and b"listen_unavailable" in err
        finally:
            await fake.stop()

    asyncio.run(scenario())
