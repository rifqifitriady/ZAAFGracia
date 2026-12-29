"""Reconcile of one Gateway against the fake API server, a real `gatewayd check`, the real ledger and the real core:
the happy path and the rows of the design's failure-mode table that belong to the controller (K1 design 9.5 and 13)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

import grpc
import pytest
from test_distribution import CAPS, LABELS, SET, Harness, Node, eventually
from test_tls_secrets import secret as tls_secret
from tls_material import make_ca, server_pair

from gateway_controller.kube import ApiError, KubeClient, TokenSource
from gateway_controller.ledger import Revision
from gateway_controller.reconcile import Reconciler, Retry
from gateway_controller.settings import ListenerMapping
from gateway_controller.status import StatusWriter
from gateway_controller.tls_secrets import TlsSecrets
from gateway_controller.trim import INSTALLATION_ANNOTATION, class_trim, gateway_trim
from gateway_controller.validate import Validator

NS = "gateway-system"
GATEWAYS = "/apis/gateway.networking.k8s.io/v1/gateways"
CLASSES = "/apis/gateway.networking.k8s.io/v1/gatewayclasses"
SECRETS = "/api/v1/secrets"
CONTROLLER = "gateway.example.org/controller"
MINE = "gateway-system/zaaf-gracia-controller"


def raw_gateway(name: str = "public", *listeners: dict[str, Any], klass: str = "zaaf", deleting: bool = False) -> dict[str, Any]:
    meta: dict[str, Any] = {"namespace": NS, "name": name, "generation": 1, "uid": f"uid-{name}"}
    if deleting:
        meta["deletionTimestamp"] = "2026-12-28T10:00:00Z"
    return {
        "apiVersion": "gateway.networking.k8s.io/v1", "kind": "Gateway", "metadata": meta,
        "spec": {"gatewayClassName": klass, "listeners": list(listeners) or [{"name": "http", "port": 80, "protocol": "HTTP"}]},
    }  # fmt: skip


def raw_class(name: str = "zaaf", claim: str | None = None, controller: str = CONTROLLER, **spec: Any) -> dict[str, Any]:
    meta: dict[str, Any] = {"name": name, "generation": 1}
    if claim is not None:
        meta["annotations"] = {INSTALLATION_ANNOTATION: claim}
    return {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "GatewayClass", "metadata": meta, "spec": {"controllerName": controller, **spec}}


def https_listener(secret_name: str = "public-tls") -> dict[str, Any]:
    return {"name": "https", "port": 443, "protocol": "HTTPS", "tls": {"mode": "Terminate", "certificateRefs": [{"name": secret_name}]}}


class Stores:
    """The informer stores, re-trimmed from the fake API server's objects at each read."""

    def __init__(self, fake: Any) -> None:
        self.fake = fake
        self.capped: set[tuple[str, str]] = set()
        self.own: set[str] = {"zaaf", "theirs"}  # the classes the Gateway trim keeps; a deleted class stays here, as in a store that is not re-trimmed
        self._gateway_trim = gateway_trim(lambda: frozenset(self.own))
        self._class_trim = class_trim(CONTROLLER)

    def gateway(self, namespace: str, name: str) -> dict[str, Any] | None:
        raw = self.fake.objects.get(GATEWAYS, {}).get((namespace, name))
        return self._gateway_trim(raw) if raw is not None else None

    def over_cap(self, namespace: str, name: str) -> bool:
        return (namespace, name) in self.capped

    def gateway_class(self, name: str) -> dict[str, Any] | None:
        raw = self.fake.objects.get(CLASSES, {}).get(("", name))
        return self._class_trim(raw) if raw is not None else None

    def gateway_keys(self) -> Iterable[tuple[str, str]]:
        return list(self.fake.objects.get(GATEWAYS, {}))


class Cluster(Harness):
    """The distribution harness plus everything reconcile needs."""

    def __init__(self, tmp_path: Path, gatewayd: str, *, tls_secrets: tuple[str, ...] = ()) -> None:
        super().__init__(tmp_path)
        self.gatewayd = gatewayd
        self.tls_secrets = tls_secrets

    async def __aenter__(self) -> Cluster:
        await super().__aenter__()
        fake = self.ledger_rig.fake
        self.fake = fake
        token = self.tmp_path / "kube-token"
        token.write_text("t")
        self.client = KubeClient(fake.url, TokenSource(token))
        self.settings = replace(self.settings, sets=tuple(replace(entry, tls_secrets=self.tls_secrets) for entry in self.settings.sets))
        self.dist.settings = self.settings
        self.stores = Stores(fake)
        self.secrets = TlsSecrets(self.client, self.settings, self.metrics)
        self.validator = Validator(self.gatewayd)
        self.writer = StatusWriter(self.client, self.metrics, leading=self.dist.serving)
        self.reconciler = Reconciler(
            self.settings, self.client, self.stores, self.secrets, self.validator, self.ledger, self.dist, self.writer, self.metrics,
        )  # fmt: skip
        fake.apply(CLASSES, raw_class(claim=MINE))
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.client.aclose()
        await super().__aexit__(*exc)

    async def reconcile(self, name: str = "public") -> None:
        await self.reconciler(("Gateway", NS, name))

    def conditions(self, name: str = "public") -> dict[str, dict[str, Any]]:
        obj = self.fake.get_object(GATEWAYS, NS, name)
        return {c["type"]: c for c in obj.get("status", {}).get("conditions", [])}

    def entry(self) -> Any:
        return self.ledger.entry(SET)

    def add_pod(self, name: str = "public-dp-0") -> None:
        self.pods.pods[name] = LABELS

    def configure(self, **changes: Any) -> None:
        """Changes the controller configuration under every component that holds it."""
        self.settings = replace(self.settings, **changes)
        self.reconciler.settings = self.settings
        self.dist.settings = self.settings
        self.secrets = TlsSecrets(self.client, self.settings, self.metrics)
        self.reconciler._secrets = self.secrets

    def map_listener(self, gateway_listener: str, address: str) -> None:
        entry = self.settings.sets[0]
        self.configure(sets=(replace(entry, listeners=(*entry.listeners, ListenerMapping(gateway_listener, address))),))


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture
def gatewayd(gatewayd_bin: Path) -> str:
    return str(gatewayd_bin)


@pytest.fixture(scope="module")
def pair(tmp_path_factory: pytest.TempPathFactory) -> tuple[bytes, bytes]:
    directory = tmp_path_factory.mktemp("pki")
    return server_pair(directory, make_ca(directory, "ca"))


def test_an_http_gateway_is_allocated_installed_and_programmed_only_after_a_node_acks(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            entry = c.entry()
            assert (entry.generation, entry.lease_seconds) == (1, 60) and entry.epoch >= int(time.time()) - 5
            snapshot = c.dist.installed(SET)
            assert snapshot is not None and (snapshot.epoch, snapshot.generation) == (entry.epoch, 1)
            assert snapshot.required == ("routing", "managed", "managed_staleness", "kubernetes_source") and snapshot.source_prefix == "kubernetes"
            states = c.conditions()
            assert states["Accepted"]["status"] == "True" and states["Accepted"]["observedGeneration"] == 1
            assert (states["Programmed"]["status"], states["Programmed"]["reason"]) == ("False", "Pending")  # sent is not applied

            c.add_pod()
            node = Node(c, "public-dp-0")
            node.hello()
            received = await node.snapshot()
            assert received.revision.source_id == f"kubernetes:{SET}" and received.max_stale_seconds == 60
            node.ack(received)
            await eventually(lambda: c.dist.report(SET).current == 1)
            await c.reconcile()
            assert (c.conditions()["Programmed"]["status"], c.conditions()["Programmed"]["reason"]) == ("True", "Programmed")
            await node.close()

    run(scenario())


def test_the_same_inputs_do_not_allocate_again_and_the_status_is_not_rewritten(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            puts, patches = len(c.fake.seen("PUT")), len(c.fake.seen("PATCH"))
            for _ in range(3):
                await c.reconcile()
            assert len(c.fake.seen("PUT")) == puts and len(c.fake.seen("PATCH")) == patches
            assert c.entry().generation == 1

    run(scenario())


def test_a_gateway_no_set_maps_is_not_mapped_and_gets_no_generation(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway("stray"))
            await c.reconcile("stray")
            accepted = c.conditions("stray")["Accepted"]
            assert accepted["reason"] == "Pending" and accepted["message"].startswith("not mapped")
            assert c.ledger.entries() == {} and c.dist.installed(SET) is None

    run(scenario())


def test_a_gateway_of_another_class_or_installation_is_left_alone(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(CLASSES, raw_class("other", claim="elsewhere/their-controller"))
            c.fake.apply(GATEWAYS, raw_gateway(klass="other"))
            await c.reconcile()
            assert not c.fake.seen("PATCH") and c.ledger.entries() == {}
            c.fake.apply(CLASSES, raw_class("zaaf", claim=None))  # our class, claim removed: not claimed by us yet
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            assert not c.fake.seen("PATCH") and c.ledger.entries() == {}

    run(scenario())


def test_an_unclaimed_class_is_claimed_and_a_class_of_another_installation_is_not_touched(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(CLASSES, raw_class("zaaf", claim=None))
            await c.reconciler(("GatewayClass", "", "zaaf"))
            stored = c.fake.get_object(CLASSES, "", "zaaf")
            assert stored["metadata"]["annotations"][INSTALLATION_ANNOTATION] == MINE
            assert c.fake.get_object(CLASSES, "", "zaaf")["status"]["conditions"][0]["status"] == "True"
            c.fake.apply(CLASSES, raw_class("rival", claim="elsewhere/their-controller"))
            await c.reconciler(("GatewayClass", "", "rival"))
            assert "status" not in c.fake.get_object(CLASSES, "", "rival") and c.reconciler.foreign_classes == {"rival"}
            assert "gateway_controller_ownership_conflicts_total 1" in c.metrics.render()
            c.fake.apply(CLASSES, raw_class("params", claim=MINE, parametersRef={"group": "x", "kind": "Y", "name": "z"}))
            await c.reconciler(("GatewayClass", "", "params"))
            assert c.fake.get_object(CLASSES, "", "params")["status"]["conditions"][0]["reason"] == "InvalidParameters"

    run(scenario())


def test_a_class_taken_over_by_another_installation_closes_the_streams_of_its_sets_at_once(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            c.add_pod()
            node = Node(c, "public-dp-0")
            node.hello()
            await node.snapshot()
            c.fake.apply(CLASSES, raw_class("zaaf", claim="elsewhere/their-controller"))
            await c.reconciler(("GatewayClass", "", "zaaf"))  # one reconcile of the class, no registry recheck
            assert await node.end() == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
            assert c.dist.installed(SET) is None and c.reconciler.foreign_classes == {"zaaf"}
            await c.reconciler(("GatewayClass", "", "zaaf"))
            assert "gateway_controller_ownership_conflicts_total 1" in c.metrics.render(), "counted once per takeover, not per resync"
            await node.close()

    run(scenario())


def test_a_snapshot_kept_back_while_the_source_is_unhealthy_is_offered_when_the_key_is_retried(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            c.reasons.append("lease_stale")
            with pytest.raises(Retry):
                await c.reconcile()
            assert c.dist.installed(SET) is not None, "stored, not offered"
            programmed = c.conditions()["Programmed"]
            assert (programmed["status"], programmed["reason"]) == ("Unknown", "Pending") and programmed["message"].startswith("source unhealthy")
            puts = len(c.fake.seen("PUT"))
            c.reasons.clear()
            await c.reconcile()  # the retry
            assert len(c.fake.seen("PUT")) == puts and c.entry().generation == 1, "nothing is allocated twice"
            c.add_pod()
            node = Node(c, "public-dp-0")
            node.hello()
            assert (await node.snapshot()).revision.generation == 1
            await node.close()

    run(scenario())


def test_an_unsupported_listener_is_not_accepted_and_the_previous_generation_stays(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            first = c.dist.installed(SET)
            bad = raw_gateway("public", {"name": "http", "port": 80, "protocol": "TCP"})
            bad["metadata"]["generation"] = 2
            c.fake.apply(GATEWAYS, bad)
            await c.reconcile()
            cond = c.conditions()
            assert (cond["Accepted"]["status"], cond["Accepted"]["reason"]) == ("False", "ListenersNotValid")
            assert cond["Accepted"]["message"] == "listener http: listener_protocol_unsupported" and cond["Accepted"]["observedGeneration"] == 2
            assert cond["Programmed"]["reason"] == "Invalid"
            assert c.dist.installed(SET) is first and c.entry().generation == 1

    run(scenario())


def test_a_listener_without_a_mapping_is_refused_by_name_and_nothing_is_allocated(tmp_path: Path, gatewayd: str, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd, tls_secrets=("public-tls",)) as c:
            c.fake.apply(SECRETS, tls_secret("public-tls", certificate, key))
            c.fake.apply(GATEWAYS, raw_gateway("public", {"name": "http", "port": 80, "protocol": "HTTP"}, https_listener()))
            # The set maps `http` only.
            await c.reconcile()
            assert c.conditions()["Accepted"]["message"] == "listener https: listener_unmapped"
            assert c.dist.installed(SET) is None and c.ledger.entries() == {}

    run(scenario())


def test_https_with_a_mapped_listener_is_published_with_its_bundle_and_rotates(tmp_path: Path, gatewayd: str, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd, tls_secrets=("public-tls",)) as c:
            c.map_listener("https", "0.0.0.0:8443")
            c.fake.apply(SECRETS, tls_secret("public-tls", certificate, key))
            c.fake.apply(GATEWAYS, raw_gateway("public", {"name": "http", "port": 80, "protocol": "HTTP"}, https_listener()))
            await c.reconcile()
            first = c.dist.installed(SET)
            assert first is not None and "secret_bundle" in first.required and "https_listeners" in first.required and len(first.pins) == 2
            assert c.entry().secrets_sha256 != "" and c.entry().generation == 1
            document = first.document
            # Rotation: a changed value is a new generation although the document bytes are equal.
            c.fake.apply(SECRETS, tls_secret("public-tls", certificate + b"\n", key))
            await c.secrets.poll_once()
            await c.reconcile()
            second = c.dist.installed(SET)
            assert second is not None and second.document == document and second.generation == 2 and second.epoch == first.epoch
            assert [p.pin.version for p in second.pins] != [p.pin.version for p in first.pins]
            # The Secret disappears: Accepted turns False, nothing is allocated, the last good generation stays.
            c.fake.remove(SECRETS, NS, "public-tls")
            await c.secrets.poll_once()
            await c.reconcile()
            assert c.dist.installed(SET) is second and c.entry().generation == 2
            cond = c.conditions()
            assert cond["Accepted"]["message"] == "listener https: certificate_invalid" and cond["Programmed"]["reason"] == "Invalid"
            # It returns: a new generation follows.
            c.fake.apply(SECRETS, tls_secret("public-tls", certificate + b"\n\n", key))
            await c.secrets.poll_once()
            await c.reconcile()
            assert c.entry().generation == 3 and c.conditions()["Accepted"]["status"] == "True"

    run(scenario())


def test_a_secret_the_set_does_not_list_is_forbidden(tmp_path: Path, gatewayd: str, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.map_listener("https", "0.0.0.0:8443")
            c.fake.apply(SECRETS, tls_secret("public-tls", certificate, key))
            c.fake.apply(GATEWAYS, raw_gateway("public", https_listener()))
            await c.reconcile()
            assert c.conditions()["Accepted"]["message"] == "listener https: secret_forbidden"
            assert not [r for r in c.fake.seen("GET") if "secrets" in r.path]  # nothing outside `tls_secrets` is ever read

    run(scenario())


def test_a_gateway_that_is_deleted_retires_its_set_and_closes_the_streams_but_keeps_the_ledger_entry(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            c.add_pod()
            node = Node(c, "public-dp-0")
            node.hello()
            await node.snapshot()
            c.fake.remove(GATEWAYS, NS, "public")
            await c.reconcile()
            assert await node.end() == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
            assert c.dist.installed(SET) is None and c.entry().generation == 1
            assert SET not in c.reconciler.live_set_ids()
            await c.ledger.collect(c.reconciler.live_set_ids())
            assert c.ledger.entry(SET).retired_at is not None  # type: ignore[union-attr]
            await node.close()

    run(scenario())


def test_a_gateway_over_the_cap_is_limit_exceeded(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            stray = raw_gateway("late")
            c.fake.apply(GATEWAYS, stray)
            c.stores.capped.add((NS, "late"))
            real = c.stores.gateway
            c.stores.gateway = lambda ns, name: None if (ns, name) in c.stores.capped else real(ns, name)  # type: ignore[method-assign]
            await c.reconcile("late")
            cond = c.conditions("late")
            assert cond["Accepted"]["reason"] == "Pending" and cond["Accepted"]["message"].startswith("limit exceeded")
            assert cond["Accepted"]["observedGeneration"] == 1
            assert c.ledger.entries() == {}

    run(scenario())


def _fake_checker(tmp_path: Path, body: str) -> str:
    import stat
    import sys

    script = tmp_path / "checker"
    script.write_text(f"#!{sys.executable}\nimport json, sys\nif sys.argv[1:] == ['--version']:\n    print('gatewayd fake')\n    sys.exit(0)\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def test_a_document_the_node_check_refuses_keeps_the_previous_generation_and_names_the_code(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            first = c.dist.installed(SET)
            c.validator = Validator(_fake_checker(tmp_path, 'print(json.dumps({"valid": False, "errors": [{"code": "SCHEMA_VIOLATION", "pointer": "/spec/limits", "message": "m"}]})); sys.exit(1)'))
            c.reconciler._validator = c.validator
            changed = raw_gateway("public", {"name": "http", "port": 80, "protocol": "HTTP"}, {"name": "alt", "port": 81, "protocol": "HTTP"})
            changed["metadata"]["generation"] = 2
            c.fake.apply(GATEWAYS, changed)
            c.map_listener("alt", "0.0.0.0:8081")
            await c.reconcile()
            cond = c.conditions()
            assert cond["Accepted"]["status"] == "True"
            assert (cond["Programmed"]["status"], cond["Programmed"]["reason"]) == ("False", "Invalid")
            assert "SCHEMA_VIOLATION at /spec/limits" in cond["Programmed"]["message"]
            assert c.dist.installed(SET) is first and c.entry().generation == 1
            assert 'gateway_controller_reconcile_errors_total{reason="check_failed"} 1' in c.metrics.render()

    run(scenario())


def test_a_missing_gatewayd_raises_for_a_retry_and_makes_the_source_unhealthy(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.validator = Validator(str(tmp_path / "absent"))
            c.reconciler._validator = c.validator
            c.fake.apply(GATEWAYS, raw_gateway())
            with pytest.raises(Retry):
                await c.reconcile()
            assert not c.validator.runnable and c.ledger.entries() == {} and c.dist.installed(SET) is None
            assert 'reconcile_errors_total{reason="validator_unavailable"} 1' in c.metrics.render()

    run(scenario())


def test_a_ledger_that_cannot_be_written_allocates_nothing_and_a_retry_succeeds(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            c.fake.fail("PUT", f"/api/v1/namespaces/{NS}/configmaps/zaaf-gracia-ledger", 500, "InternalError", count=1)
            with pytest.raises(Retry):
                await c.reconcile()
            assert c.dist.installed(SET) is None and c.ledger.entries() == {}
            assert 'reconcile_errors_total{reason="ledger_unavailable"} 1' in c.metrics.render()
            await c.reconcile()
            assert c.entry().generation == 1 and c.dist.installed(SET) is not None

    run(scenario())


def test_a_replica_that_lost_the_lease_writes_and_installs_nothing(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            c.leader = False
            await c.reconcile()
            assert c.ledger.entries() == {} and c.dist.installed(SET) is None
            assert not [r for r in c.fake.seen("PUT") if "configmaps" in r.path]

    run(scenario())


def test_a_status_conflict_is_retried_by_the_queue(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            c.fake.fail("PATCH", f"/apis/gateway.networking.k8s.io/v1/namespaces/{NS}/gateways/public/status", 409, "Conflict", count=2)
            with pytest.raises(ApiError):
                await c.reconcile()
            assert 'reconcile_errors_total{reason="status_conflict"} 1' in c.metrics.render()
            await c.reconcile()
            assert c.conditions()["Accepted"]["status"] == "True"

    run(scenario())


def test_a_permanent_nack_and_a_restart_request_reach_the_condition(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            c.add_pod()
            node = Node(c, "public-dp-0")
            node.hello()
            received = await node.snapshot()
            node.nack(received, "RESTART_REQUIRED")
            await eventually(lambda: c.dist.report(SET).nack is not None)
            await c.reconcile()
            cond = c.conditions()["Programmed"]
            assert (cond["status"], cond["reason"]) == ("False", "Pending") and "RESTART_REQUIRED" in cond["message"]
            await node.close()
            second = Node(c, "public-dp-0")
            second.hello()
            again = await second.snapshot()
            second.nack(again, "TLS_INVALID")
            await eventually(lambda: (c.dist.report(SET).nack is not None and c.dist.report(SET).nack.permanent))  # type: ignore[union-attr]
            await c.reconcile()
            cond = c.conditions()["Programmed"]
            assert (cond["status"], cond["reason"], cond["message"]) == ("False", "Invalid", "a node refused this generation (TLS_INVALID)")
            await second.close()

    run(scenario())


def test_a_ledger_that_fell_behind_the_nodes_is_raised_by_the_next_reconcile_and_the_node_takes_it(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            c.add_pod()
            first = c.entry()
            node = Node(c, "public-dp-0")
            # The node runs a revision far above the ledger (the ledger was reset or restored).
            ahead = Revision(first.epoch + 500, 40, c.dist.installed(SET).sha256.hex())  # type: ignore[union-attr]
            node.hello(ahead)
            await eventually(lambda: 'ledger_behind_nodes_total{trigger="hello"} 1' in c.metrics.render())
            stale = await node.snapshot()  # the stream opened with the old revision, which the node refuses
            node.nack(stale, "EPOCH_STALE", active=ahead)
            await eventually(lambda: 'status="nack"' in c.metrics.render())
            await c.reconcile()
            raised = c.entry()
            assert (raised.epoch, raised.generation) == (first.epoch + 501, 1)
            received = await node.snapshot()
            assert int(received.revision.epoch) == first.epoch + 501 and received.revision.generation == 1
            await node.close()

    run(scenario())


def test_a_change_of_the_lease_is_a_new_generation_sent_to_the_connected_node(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            c.add_pod()
            node = Node(c, "public-dp-0")
            node.hello()
            node.ack(await node.snapshot())
            await eventually(lambda: c.dist.report(SET).current == 1)
            c.configure(source_lease_seconds=90)  # the lease sits outside the document hash, so this is a new generation
            await c.reconcile()
            second = await node.snapshot()
            assert second.revision.generation == 2 and second.max_stale_seconds == 90
            await node.close()

    run(scenario())


def test_a_standby_replica_reads_and_writes_nothing(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            c.fake.apply(CLASSES, raw_class("zaaf", claim=None))
            c.leader = False
            await c.reconcile()
            await c.reconciler(("GatewayClass", "", "zaaf"))
            assert not c.fake.seen("PATCH") and not [r for r in c.fake.seen("GET") if "/status" in r.path or r.path.endswith("/gateways/public")]
            assert not [r for r in c.fake.seen("GET") if "secrets" in r.path] and c.ledger.entries() == {}
            assert "annotations" not in c.fake.get_object(CLASSES, "", "zaaf")["metadata"], "a standby does not claim a class"

    run(scenario())


def test_a_lease_lost_while_the_check_runs_writes_installs_and_patches_nothing(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            real = c.validator.check

            async def check_then_lose_the_lease(document: bytes) -> Any:
                verdict = await real(document)
                c.leader = False
                return verdict

            c.validator.check = check_then_lose_the_lease  # type: ignore[method-assign]
            await c.reconcile()
            assert c.ledger.entries() == {} and c.dist.installed(SET) is None
            assert not c.fake.seen("PATCH") and not [r for r in c.fake.seen("PUT") if "configmaps" in r.path]

    run(scenario())


def test_a_pass_that_straddles_a_leader_term_installs_nothing_and_is_retried(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            real = c.validator.check

            async def check_across_a_reelection(document: bytes) -> Any:
                verdict = await real(document)
                c.dist.forget_view()  # the Lease was lost and won again while this pass ran
                return verdict

            c.validator.check = check_across_a_reelection  # type: ignore[method-assign]
            with pytest.raises(Retry):
                await c.reconcile()
            assert c.dist.installed(SET) is None
            puts = len([r for r in c.fake.seen("PUT") if "configmaps" in r.path])
            c.validator.check = real  # type: ignore[method-assign]
            await c.reconcile()
            assert c.dist.installed(SET) is not None and c.entry().generation == 1
            assert len([r for r in c.fake.seen("PUT") if "configmaps" in r.path]) == puts, "the retry finds the entry the first pass allocated"

    run(scenario())


def test_a_secret_that_cannot_be_read_is_retried_not_reported_as_invalid(tmp_path: Path, gatewayd: str, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd, tls_secrets=("public-tls",)) as c:
            c.map_listener("https", "0.0.0.0:8443")
            c.fake.apply(SECRETS, tls_secret("public-tls", certificate, key))
            c.fake.apply(GATEWAYS, raw_gateway("public", {"name": "http", "port": 80, "protocol": "HTTP"}, https_listener()))
            c.fake.fail("GET", f"/api/v1/namespaces/{NS}/secrets/public-tls", 500, "InternalError", count=1)
            with pytest.raises(Retry):
                await c.reconcile()
            assert 'reconcile_errors_total{reason="secret_unavailable"} 1' in c.metrics.render()
            assert not c.fake.seen("PATCH") and c.ledger.entries() == {}
            await c.reconcile()
            assert c.conditions()["Accepted"]["status"] == "True" and c.entry().generation == 1

    run(scenario())


def test_a_class_outside_the_configured_list_is_left_alone(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.configure(classes=("another",))
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            await c.reconciler(("GatewayClass", "", "zaaf"))
            assert not c.fake.seen("PATCH") and c.ledger.entries() == {} and c.dist.installed(SET) is None

    run(scenario())


def test_a_pod_key_rechecks_the_nodes(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            calls: list[int] = []
            c.reconciler._recheck = lambda: calls.append(1)
            await c.reconciler(("Pod", NS, "public-dp-0"))
            assert calls == [1]

    run(scenario())


async def served_node(c: Cluster) -> Node:
    """A Gateway reconciled and served, and a node of its set with the stream open."""
    c.fake.apply(GATEWAYS, raw_gateway())
    await c.reconcile()
    c.add_pod()
    node = Node(c, "public-dp-0")
    node.hello()
    await node.snapshot()
    return node


async def assert_retired(c: Cluster, node: Node) -> None:
    assert await node.end() == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
    assert c.dist.installed(SET) is None and SET not in c.reconciler.live_set_ids() and not c.reconciler.serves(SET)
    assert "gateway_controller_sets 0" in c.metrics.render()
    await node.close()


def test_a_gateway_moved_to_a_class_another_installation_holds_is_retired_in_one_reconcile(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            node = await served_node(c)
            assert SET in c.reconciler.live_set_ids()
            c.fake.apply(CLASSES, raw_class("theirs", claim="elsewhere/their-controller"))
            c.fake.apply(GATEWAYS, raw_gateway(klass="theirs"))
            await c.reconcile()
            await assert_retired(c, node)

    run(scenario())


def test_a_class_that_is_deleted_retires_the_sets_of_its_gateways_in_one_reconcile(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            node = await served_node(c)
            c.fake.remove(CLASSES, "", "zaaf")
            await c.reconciler(("GatewayClass", "", "zaaf"))
            await assert_retired(c, node)

    run(scenario())


def test_a_gateway_whose_class_is_not_in_the_configured_list_is_retired_in_one_reconcile(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            node = await served_node(c)
            c.configure(classes=("another",))
            await c.reconcile()
            await assert_retired(c, node)

    run(scenario())


def test_a_class_dropped_from_the_configured_list_retires_the_sets_of_its_gateways(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            node = await served_node(c)
            c.configure(classes=("another",))
            await c.reconciler(("GatewayClass", "", "zaaf"))
            await assert_retired(c, node)

    run(scenario())


def test_a_gateway_being_deleted_is_retired_and_its_stream_closed(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            node = await served_node(c)
            c.fake.apply(GATEWAYS, raw_gateway(deleting=True))
            await c.reconcile()
            await assert_retired(c, node)
            assert c.entry().generation == 1, "the ledger entry keeps its history"

    run(scenario())


def test_a_leader_whose_ledger_read_failed_reads_it_again_and_installs(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            c.ledger.loaded = False  # a read after a conflict failed
            c.configure(source_lease_seconds=90)  # a new generation is due
            await c.reconcile()
            assert c.ledger.loaded and c.entry().generation == 2
            installed = c.dist.installed(SET)
            assert installed is not None and installed.generation == 2

    run(scenario())


def test_a_ledger_that_still_cannot_be_read_raises_a_retry_and_the_next_pass_recovers(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            await c.reconcile()
            c.ledger.loaded = False
            c.configure(source_lease_seconds=90)
            c.fake.fail("GET", f"/api/v1/namespaces/{NS}/configmaps/zaaf-gracia-ledger", 500, "InternalError", count=1)
            with pytest.raises(Retry):
                await c.reconcile()
            assert not c.ledger.loaded and c.entry().generation == 1
            assert 'reconcile_errors_total{reason="ledger_unavailable"} 1' in c.metrics.render()
            await c.reconcile()
            assert c.ledger.loaded and c.entry().generation == 2

    run(scenario())


def test_a_standby_does_not_read_the_ledger_when_it_is_not_loaded(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            c.leader = False
            c.ledger.loaded = False
            gets = len(c.fake.seen("GET"))
            await c.reconcile()
            assert len(c.fake.seen("GET")) == gets and not c.ledger.loaded

    run(scenario())


def test_a_secret_read_that_ends_after_forget_keeps_no_key_material(tmp_path: Path, gatewayd: str, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd, tls_secrets=("public-tls",)) as c:
            c.fake.apply(SECRETS, tls_secret("public-tls", certificate, key))
            real = c.client.get

            async def get_then_stop_leading(*args: Any, **kwargs: Any) -> Any:
                result = await real(*args, **kwargs)
                c.secrets.forget()  # the replica stopped leading while the read was in flight
                return result

            c.client.get = get_then_stop_leading  # type: ignore[method-assign]
            await c.secrets.refresh(NS, ("public-tls",))
            assert not c.secrets.known(NS, ("public-tls",)) and c.secrets.loaded() == 0
            c.client.get = real  # type: ignore[method-assign]
            await c.secrets.refresh(NS, ("public-tls",))
            assert c.secrets.loaded() == 1

    run(scenario())


LEDGER_PATH = f"/api/v1/namespaces/{NS}/configmaps/zaaf-gracia-ledger"


def after_the_ledger_is_read(c: Cluster, then: Any) -> None:
    """Runs `then` right after the ledger's ConfigMap has been read, the moment the reconcile is waiting on."""
    api = c.ledger._api
    real = api.get

    async def get(resource: Any, name: str) -> Any:
        result = await real(resource, name)
        if name == "zaaf-gracia-ledger":
            then()
        return result

    api.get = get  # type: ignore[method-assign]


def test_a_lease_lost_while_the_ledger_is_read_again_writes_patches_and_installs_nothing(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            c.ledger.unload()
            after_the_ledger_is_read(c, lambda: setattr(c, "leader", False))
            await c.reconcile()
            assert c.ledger.loaded and c.ledger.entries() == {} and c.dist.installed(SET) is None
            assert not [r for r in c.fake.requests if r.method in ("PUT", "PATCH", "POST")], "nothing is written while the Lease is gone"
            assert c.fake.get_object(GATEWAYS, NS, "public").get("status") is None

    run(scenario())


def test_a_term_that_changes_while_the_ledger_is_read_again_raises_a_retry_and_the_retry_installs_without_a_second_ledger_write(tmp_path: Path, gatewayd: str) -> None:
    async def scenario() -> None:
        async with Cluster(tmp_path, gatewayd) as c:
            c.fake.apply(GATEWAYS, raw_gateway())
            c.ledger.unload()
            after_the_ledger_is_read(c, c.dist.forget_view)  # the Lease was lost and won back while the read was under way: a new term
            with pytest.raises(Retry):
                await c.reconcile()
            assert c.dist.installed(SET) is None, "the pass of the earlier term installs nothing"
            written = [r for r in c.fake.requests if r.method == "PUT" and r.path == LEDGER_PATH]
            assert len(written) == 1 and c.entry().generation == 1
            await c.reconcile()
            installed = c.dist.installed(SET)
            assert installed is not None and installed.generation == 1
            assert len([r for r in c.fake.requests if r.method == "PUT" and r.path == LEDGER_PATH]) == 1, "the retry finds the entry written and allocates nothing"

    run(scenario())
