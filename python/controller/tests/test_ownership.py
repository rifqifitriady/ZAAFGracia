"""The claim on a GatewayClass, the derived set id, and the authorization of a node id (K1 design 7)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fake_kube import FakeKube

from gateway_controller.kube import GATEWAY_CLASSES, Conflict, KubeClient, NotFound, TokenSource
from gateway_controller.ownership import (
    CONTENDED,
    FOREIGN,
    MISSING,
    OURS,
    SET_NAMESPACE,
    Overflow,
    PodAuthorization,
    PodLookup,
    claim_class,
    node_set,
    set_id_for,
    set_ids,
    takeover_class,
)
from gateway_controller.settings import parse_settings
from gateway_controller.trim import INSTALLATION_ANNOTATION

GC = "/apis/gateway.networking.k8s.io/v1/gatewayclasses"
MINE = "gateway-system/zaaf-gracia-controller"
THEIRS = "other-system/zaaf-gracia-controller"


def entry(name: str, statefulset: str, namespace: str = "gateway-system", labels: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "gateway": {"namespace": "gateway-system", "name": name},
        "data_plane": {"namespace": namespace, "statefulset": statefulset, "pod_labels": labels or {"app": statefulset}},
        "listeners": [{"gateway_listener": "http", "address": "0.0.0.0:8080"}],
    }


def settings_with(*sets: dict[str, Any]) -> Any:
    return parse_settings(
        {
            "cluster_id": "test-eu1",
            "namespace": "gateway-system",
            "watch_namespaces": ["gateway-system"],
            "sets": list(sets),
            "distributor": {"certificate_file": "/a", "private_key_file": "/b", "client_ca_file": "/c"},
        }
    )


def gclass(name: str, claim: str | None = None) -> dict[str, Any]:
    meta: dict[str, Any] = {"name": name}
    if claim is not None:
        meta["annotations"] = {INSTALLATION_ANNOTATION: claim}
    return {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "GatewayClass", "metadata": meta, "spec": {"controllerName": "gateway.example.org/controller"}}


async def with_client(tmp_path: Path, fake: FakeKube) -> KubeClient:
    token = tmp_path / "token"
    token.write_text("t")
    return KubeClient(fake.url, TokenSource(token))


def test_the_set_id_is_derived_from_the_cluster_and_the_gateway_name_only() -> None:
    one = set_id_for("prod-eu1", "gateway-system", "public")
    assert one == set_id_for("prod-eu1", "gateway-system", "public")
    assert one.version == 5 and isinstance(one, UUID)
    assert len({one, set_id_for("prod-eu2", "gateway-system", "public"), set_id_for("prod-eu1", "team-a", "public"), set_id_for("prod-eu1", "gateway-system", "other")}) == 4
    assert str(SET_NAMESPACE) == "c191b862-140c-4367-9953-fcbdef6ebb7d"
    # A fixed vector: a change here would rename every set of every installation.
    assert str(set_id_for("example", "gateway-system", "public")) == "4778f1b0-97fc-5f80-9fb7-7a7e44eb34c4"


def test_every_configured_set_has_its_own_id() -> None:
    settings = settings_with(entry("a", "a-dp"), entry("b", "b-dp"))
    found = set_ids(settings)
    assert len(found) == 2
    assert found[set_id_for("test-eu1", "gateway-system", "a")].gateway_name == "a"


def test_the_claim_is_written_once_and_read_back() -> None:
    async def main(tmp_path: Path) -> None:
        fake = FakeKube()
        await fake.start()
        fake.apply(GC, gclass("rust-gateway"))
        try:
            api = await with_client(tmp_path, fake)
            assert await claim_class(api, MINE, "rust-gateway") == OURS
            stored = fake.get_object(GC, "", "rust-gateway")
            assert stored["metadata"]["annotations"][INSTALLATION_ANNOTATION] == MINE
            patches = [r for r in fake.seen("PATCH")]
            assert len(patches) == 1
            assert await claim_class(api, MINE, "rust-gateway") == OURS
            assert len(fake.seen("PATCH")) == 1, "a held claim is not written again"
            await api.aclose()
        finally:
            await fake.stop()

    run(main)


def test_a_class_claimed_by_another_installation_is_not_taken() -> None:
    async def main(tmp_path: Path) -> None:
        fake = FakeKube()
        await fake.start()
        fake.apply(GC, gclass("rust-gateway", claim=THEIRS))
        try:
            api = await with_client(tmp_path, fake)
            assert await claim_class(api, MINE, "rust-gateway") == FOREIGN
            assert fake.get_object(GC, "", "rust-gateway")["metadata"]["annotations"][INSTALLATION_ANNOTATION] == THEIRS
            assert fake.seen("PATCH") == []
            assert await claim_class(api, MINE, "gone") == MISSING
            await api.aclose()
        finally:
            await fake.stop()

    run(main)


def test_two_installations_starting_together_cannot_both_win() -> None:
    """Both read the class unclaimed; the first patch moves the resourceVersion, so the second gets a
    409, reads again and finds the other claim. The two reads are forced to happen first, and the race is
    run 200 times with the roles swapped every other round."""

    async def main(tmp_path: Path) -> None:
        fake = FakeKube()
        await fake.start()
        try:
            api = await with_client(tmp_path, fake)
            original = api.get
            state: dict[str, Any] = {}

            async def staged_get(resource: Any, name: str) -> dict[str, Any]:
                found = await original(resource, name)
                state["reads"] += 1
                if state["reads"] <= 2:  # both installations see the unclaimed class before either writes
                    if state["reads"] == 2:
                        state["gate"].set()
                    await state["gate"].wait()
                return found

            api.get = staged_get  # type: ignore[method-assign]
            for round_number in range(200):
                fake.apply(GC, gclass("rust-gateway"))
                state["reads"] = 0
                state["gate"] = asyncio.Event()
                one, other = (MINE, THEIRS) if round_number % 2 == 0 else (THEIRS, MINE)
                first, second = await asyncio.gather(claim_class(api, one, "rust-gateway"), claim_class(api, other, "rust-gateway"))
                assert sorted([first, second]) == [FOREIGN, OURS]
                holder = fake.get_object(GC, "", "rust-gateway")["metadata"]["annotations"][INSTALLATION_ANNOTATION]
                assert holder == (one if first == OURS else other)
            await api.aclose()
        finally:
            await fake.stop()

    run(main)


def test_a_patch_that_wins_on_the_last_attempt_is_ours() -> None:
    async def main(tmp_path: Path) -> None:
        fake = FakeKube()
        await fake.start()
        fake.apply(GC, gclass("rust-gateway"))
        fake.fail("PATCH", GC, 409, "Conflict", count=3)
        try:
            api = await with_client(tmp_path, fake)
            assert await claim_class(api, MINE, "rust-gateway") == OURS
            assert fake.get_object(GC, "", "rust-gateway")["metadata"]["annotations"][INSTALLATION_ANNOTATION] == MINE
            await api.aclose()
        finally:
            await fake.stop()

    run(main)


def test_a_class_deleted_between_the_read_and_the_patch_is_missing() -> None:
    async def main(tmp_path: Path) -> None:
        fake = FakeKube()
        await fake.start()
        fake.apply(GC, gclass("rust-gateway"))
        fake.fail("PATCH", GC, 404, "NotFound")
        try:
            api = await with_client(tmp_path, fake)
            assert await claim_class(api, MINE, "rust-gateway") == MISSING
            await api.aclose()
        finally:
            await fake.stop()

    run(main)


def test_an_empty_claim_is_a_claim_and_is_not_overwritten() -> None:
    async def main(tmp_path: Path) -> None:
        fake = FakeKube()
        await fake.start()
        fake.apply(GC, gclass("rust-gateway", claim=""))
        try:
            api = await with_client(tmp_path, fake)
            assert await claim_class(api, MINE, "rust-gateway") == FOREIGN
            assert fake.seen("PATCH") == []
            assert fake.get_object(GC, "", "rust-gateway")["metadata"]["annotations"][INSTALLATION_ANNOTATION] == ""
            await api.aclose()
        finally:
            await fake.stop()

    run(main)


def test_a_takeover_that_keeps_losing_the_race_raises_conflict() -> None:
    async def main(tmp_path: Path) -> None:
        fake = FakeKube()
        await fake.start()
        fake.apply(GC, gclass("rust-gateway", claim=THEIRS))
        fake.fail("PATCH", GC, 409, "Conflict", count=10)
        try:
            api = await with_client(tmp_path, fake)
            with pytest.raises(Conflict):
                await takeover_class(api, MINE, "rust-gateway")
            assert fake.get_object(GC, "", "rust-gateway")["metadata"]["annotations"][INSTALLATION_ANNOTATION] == THEIRS
            await api.aclose()
        finally:
            await fake.stop()

    run(main)


def test_a_claim_that_keeps_losing_is_contended_not_ours() -> None:
    async def main(tmp_path: Path) -> None:
        fake = FakeKube()
        await fake.start()
        fake.apply(GC, gclass("rust-gateway"))
        fake.fail("PATCH", GC, 409, "Conflict", count=10)
        try:
            api = await with_client(tmp_path, fake)
            assert await claim_class(api, MINE, "rust-gateway") == CONTENDED
            assert INSTALLATION_ANNOTATION not in fake.get_object(GC, "", "rust-gateway")["metadata"].get("annotations", {})
            await api.aclose()
        finally:
            await fake.stop()

    run(main)


def test_takeover_replaces_the_claim_and_reports_the_previous_holder() -> None:
    async def main(tmp_path: Path) -> None:
        fake = FakeKube()
        await fake.start()
        fake.apply(GC, gclass("rust-gateway", claim=THEIRS))
        fake.apply(GC, gclass("fresh"))
        try:
            api = await with_client(tmp_path, fake)
            assert await takeover_class(api, MINE, "rust-gateway") == THEIRS
            assert fake.get_object(GC, "", "rust-gateway")["metadata"]["annotations"][INSTALLATION_ANNOTATION] == MINE
            assert await takeover_class(api, MINE, "fresh") is None
            with pytest.raises(NotFound):
                await takeover_class(api, MINE, "absent")
            assert await claim_class(api, THEIRS, "rust-gateway") == FOREIGN, "the old installation sees it and stops"
            await api.aclose()
        finally:
            await fake.stop()

    run(main)


def test_the_resource_is_the_class_collection() -> None:
    assert GATEWAY_CLASSES.collection == "/apis/gateway.networking.k8s.io/v1/gatewayclasses"


@pytest.mark.parametrize(
    ("node_id", "expected"),
    [("public-dp-0", "a"), ("public-dp-12", "a"), ("other-3", "b"), ("public-dp", None), ("public-dp-", None), ("public-dp-x", None), ("public-dp-0a", None), ("public-dp-٣", None), ("unknown-0", None), ("-0", None), ("public-dp-0-1", None)],
)
def test_a_node_id_is_a_statefulset_name_and_digits(node_id: str, expected: str | None) -> None:
    settings = settings_with(entry("a", "public-dp"), entry("b", "other"))
    found = node_set(settings, node_id)
    assert (found.gateway_name if found else None) == expected


def pods(*names: str, labels: dict[str, str] | None = None, deleting: tuple[str, ...] = ()) -> dict[tuple[str, str], dict[str, Any]]:
    out = {}
    for name in names:
        meta: dict[str, Any] = {"namespace": "gateway-system", "name": name, "labels": labels or {"app": "public-dp"}}
        if name in deleting:
            meta["deletionTimestamp"] = "2026-12-28T10:00:00Z"
        out[("gateway-system", name)] = {"metadata": meta}
    return out


def authorization(store: dict[tuple[str, str], dict[str, Any]], *, active: Callable[[UUID], bool] = lambda _: True, synced: bool = True, overflow: bool = False) -> PodAuthorization:
    settings = settings_with(entry("a", "public-dp"))
    lookup = PodLookup(lambda ns, name: store.get((ns, name)), lambda: synced, lambda: overflow)
    return PodAuthorization(settings, lambda ns, selector: lookup if (ns, selector) == ("gateway-system", "app=public-dp") else None, active)


def test_a_live_pod_with_the_set_labels_is_authorized() -> None:
    auth = authorization(pods("public-dp-0"))
    assert auth.lookup("public-dp-0") == set_id_for("test-eu1", "gateway-system", "a")
    assert auth.lookup("public-dp-1") is None, "no such pod"
    assert auth.lookup("other-0") is None, "not a StatefulSet of any set"


def test_a_pod_without_the_labels_is_refused() -> None:
    assert authorization(pods("public-dp-0", labels={"app": "else"})).lookup("public-dp-0") is None


def two_label_authorization(store: dict[tuple[str, str], dict[str, Any]], *, overflow: bool = False, informer: bool = True) -> PodAuthorization:
    settings = settings_with(entry("a", "public-dp", labels={"app": "public-dp", "tier": "edge"}))
    lookup = PodLookup(lambda ns, name: store.get((ns, name)), lambda: True, lambda: overflow)
    found = lookup if informer else None
    return PodAuthorization(settings, lambda ns, selector: found if (ns, selector) == ("gateway-system", "app=public-dp,tier=edge") else None, lambda _: True)


def pod_in(namespace: str, name: str, labels: dict[str, str]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(namespace, name): {"metadata": {"namespace": namespace, "name": name, "labels": labels}}}


BOTH = {"app": "public-dp", "tier": "edge"}


@pytest.mark.parametrize(
    ("store", "informer", "node_id"),
    [
        pytest.param(pod_in("team-a", "public-dp-0", BOTH), True, "public-dp-0", id="pod of the same name in another namespace"),
        pytest.param(pod_in("gateway-system", "public-dp-0", {"app": "public-dp"}), True, "public-dp-0", id="a label key is missing"),
        pytest.param(pod_in("gateway-system", "public-dp-0", {"tier": "edge"}), True, "public-dp-0", id="the other label key is missing"),
        pytest.param(pod_in("gateway-system", "public-dp-0", {"app": "public-dp", "tier": "core"}), True, "public-dp-0", id="a label has another value"),
        pytest.param(pod_in("gateway-system", "public-dp-0", {}), True, "public-dp-0", id="no labels at all"),
        pytest.param(pod_in("gateway-system", "public-dp-0", BOTH), False, "public-dp-0", id="no informer for the selector"),
        pytest.param(pod_in("gateway-system", "public-dp-0", BOTH), True, "public-dp-00", id="an ordinal written another way"),
        pytest.param(pod_in("gateway-system", "public-dp-0", BOTH), True, "Public-dp-0", id="another case"),
    ],
)
def test_a_pod_that_does_not_match_the_set_exactly_is_denied(store: dict[tuple[str, str], dict[str, Any]], informer: bool, node_id: str) -> None:
    assert two_label_authorization(store, informer=informer).lookup(node_id) is None


def test_a_pod_with_every_label_and_extra_ones_is_authorized() -> None:
    store = pod_in("gateway-system", "public-dp-0", {**BOTH, "pod-template-hash": "abc"})
    assert two_label_authorization(store).lookup("public-dp-0") == set_id_for("test-eu1", "gateway-system", "a")


def test_an_overflowing_informer_refuses_an_id_it_does_not_hold_but_not_an_id_of_no_set() -> None:
    auth = two_label_authorization(pod_in("gateway-system", "public-dp-0", BOTH), overflow=True)
    with pytest.raises(Overflow):
        auth.lookup("public-dp-7")
    assert auth.lookup("other-0") is None, "an id of no set is refused without asking the informer"


def test_a_terminating_pod_keeps_its_authorization_until_it_is_deleted() -> None:
    store = pods("public-dp-0", deleting=("public-dp-0",))
    auth = authorization(store)
    assert auth.lookup("public-dp-0") is not None
    del store[("gateway-system", "public-dp-0")]
    assert auth.lookup("public-dp-0") is None


def test_a_retired_set_authorizes_nobody() -> None:
    assert authorization(pods("public-dp-0"), active=lambda _: False).lookup("public-dp-0") is None


def test_an_overflowing_or_unsynced_pod_informer_authorizes_no_new_id() -> None:
    with pytest.raises(Overflow):
        authorization(pods("public-dp-0"), overflow=True).lookup("public-dp-0")
    with pytest.raises(Overflow):
        authorization(pods("public-dp-0"), synced=False).lookup("public-dp-0")


def run(main: Callable[[Path], Any]) -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(main(Path(directory)))
