"""The ledger: write-ahead allocation by compare-and-swap, the epoch seed and the three recovery triggers (K1 design 8.3)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fake_kube import FakeKube

from gateway_controller.kube import KubeClient, TokenSource
from gateway_controller.ledger import (
    MAX_EPOCH,
    ONE_DAY,
    Entry,
    EpochBound,
    ForeignEntry,
    Ledger,
    LedgerCorrupt,
    LedgerFull,
    LedgerUnavailable,
    NotLeader,
    Revision,
    Want,
)
from gateway_controller.metrics import ControllerMetrics
from gateway_controller.ownership import set_id_for

CONFIG_MAPS = "/api/v1/configmaps"
NS, NAME = "gateway-system", "zaaf-gracia-ledger"
PUT = f"/api/v1/namespaces/{NS}/configmaps/{NAME}"
MINE = "gateway-system/zaaf-gracia-controller"
HASH_A, HASH_B = "a" * 64, "b" * 64
SECRETS_A, SECRETS_B = "", "c" * 64
NOW = 1_800_000_000.0
PUBLIC = set_id_for("test-eu1", NS, "public")
OTHER = set_id_for("test-eu1", NS, "other")


def want(content: str = HASH_A, secrets: str = SECRETS_A, lease: int = 60, name: str = "public") -> Want:
    return Want(NS, name, f"uid-{name}", content, secrets, lease)


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.fake = FakeKube()
        self.tmp_path = tmp_path
        self.clock = Clock()
        self.metrics = ControllerMetrics("test")
        self.leader = True
        self.clients: list[KubeClient] = []

    async def __aenter__(self) -> Rig:
        await self.fake.start()
        self.fake.apply(CONFIG_MAPS, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": NAME, "namespace": NS}, "data": {}})
        return self

    async def __aexit__(self, *exc: object) -> None:
        for client in self.clients:
            await client.aclose()
        await self.fake.stop()

    async def ledger(self, *, may_write: Callable[[], bool] | None = None, installation: str = MINE, retention: int = ONE_DAY, load: bool = True) -> Ledger:
        token = self.tmp_path / "token"
        token.write_text("t")
        client = KubeClient(self.fake.url, TokenSource(token))
        self.clients.append(client)
        ledger = Ledger(
            client, namespace=NS, config_map=NAME, installation=installation, cluster_id="test-eu1",
            may_write=may_write or (lambda: self.leader), retention_seconds=retention, wall=self.clock, metrics=self.metrics,
        )  # fmt: skip
        if load:
            await ledger.load()
        return ledger

    def data(self) -> dict[str, Any]:
        """The set entries (keys that are UUIDs) as dictionaries."""
        raw = self.fake.get_object(CONFIG_MAPS, NS, NAME).get("data", {})
        return {key: json.loads(value) for key, value in raw.items() if key != "readme" and key != "filler"}

    def put_entry(self, set_id: UUID, **fields: Any) -> None:
        obj = self.fake.get_object(CONFIG_MAPS, NS, NAME)
        entry = {
            "v": 1, "owner": "kubernetes", "installation": MINE, "cluster_id": "test-eu1",
            "gateway": {"namespace": NS, "name": "public", "uid": "u"}, "epoch": 5, "generation": 5,
            "content_sha256": HASH_A, "secrets_sha256": "", "lease_seconds": 60, "updated_at": "2026-12-24T10:00:00Z",
        }  # fmt: skip
        entry.update(fields)
        obj.setdefault("data", {})[str(set_id)] = json.dumps(entry)
        self.fake.apply(CONFIG_MAPS, obj)

    def puts(self) -> int:
        return len([r for r in self.fake.seen("PUT") if r.path == PUT])


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_a_new_entry_starts_at_the_clock_with_generation_one_and_has_the_designed_shape(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            ledger = await rig.ledger()
            entry = await ledger.allocate(PUBLIC, want())
            assert (entry.epoch, entry.generation) == (int(NOW), 1)
            stored = rig.data()[str(PUBLIC)]
            assert stored == {
                "v": 1, "owner": "kubernetes", "installation": MINE, "cluster_id": "test-eu1",
                "gateway": {"namespace": NS, "name": "public", "uid": "uid-public"}, "epoch": int(NOW), "generation": 1,
                "content_sha256": HASH_A, "secrets_sha256": "", "lease_seconds": 60, "updated_at": "2027-01-15T08:00:00Z",
            }  # fmt: skip
            assert len(rig.fake.get_object(CONFIG_MAPS, NS, NAME)["data"][str(PUBLIC)]) < 500

    run(scenario())


def test_the_epoch_seed_is_above_every_reported_epoch(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            ledger = await rig.ledger()
            high = Revision(int(NOW) + 500, 3, HASH_A)
            assert (await ledger.allocate(PUBLIC, want(), high)).epoch == int(NOW) + 501
            low = Revision(7, 9, HASH_A)
            assert (await ledger.allocate(OTHER, want(name="other"), low)).epoch == int(NOW)

    run(scenario())


def test_only_a_change_of_content_secrets_or_lease_is_a_new_generation(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            ledger = await rig.ledger()
            first = await ledger.allocate(PUBLIC, want())
            assert rig.puts() == 1
            assert await ledger.allocate(PUBLIC, want()) == first and rig.puts() == 1  # nothing to write
            steps = [want(content=HASH_B), want(content=HASH_B, secrets=SECRETS_B), want(content=HASH_B, secrets=SECRETS_B, lease=120)]
            for number, change in enumerate(steps, start=2):
                entry = await ledger.allocate(PUBLIC, change)
                assert (entry.epoch, entry.generation) == (first.epoch, number)
            assert rig.puts() == 4

    run(scenario())


def test_the_entry_is_written_before_allocate_returns_and_a_failed_write_returns_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            ledger = await rig.ledger()
            await ledger.allocate(PUBLIC, want())
            rig.fake.fail("PUT", PUT, 500, "InternalError", count=1)
            with pytest.raises(LedgerUnavailable):
                await ledger.allocate(PUBLIC, want(content=HASH_B))
            assert rig.data()[str(PUBLIC)]["generation"] == 1
            assert (await ledger.allocate(PUBLIC, want(content=HASH_B))).generation == 2

    run(scenario())


def test_two_writers_on_different_sets_both_land_with_the_conflict_counted(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            one, two = await rig.ledger(), await rig.ledger()
            a, b = await asyncio.gather(one.allocate(PUBLIC, want()), two.allocate(OTHER, want(name="other")))
            assert (a.generation, b.generation) == (1, 1) and set(rig.data()) == {str(PUBLIC), str(OTHER)}
            assert "gateway_controller_ledger_cas_conflicts_total 1" in rig.metrics.render()

    run(scenario())


def test_a_conflict_on_the_same_set_gives_distinct_generations(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            one, two = await rig.ledger(), await rig.ledger()
            await one.allocate(PUBLIC, want())
            await two.load()
            await one.allocate(PUBLIC, want(content=HASH_B))  # generation 2, two is behind
            entry = await two.allocate(PUBLIC, want(content=b"d".hex() * 32))
            assert entry.generation == 3 and rig.data()[str(PUBLIC)]["generation"] == 3

    run(scenario())


def test_a_deposed_leader_cannot_write(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            old_alive = {"on": True}
            old = await rig.ledger(may_write=lambda: old_alive["on"])
            await old.allocate(PUBLIC, want())
            old_alive["on"] = False  # the Lease is gone
            new = await rig.ledger()
            await new.allocate(PUBLIC, want(content=HASH_B))
            before = rig.puts()
            with pytest.raises(NotLeader):
                await old.allocate(PUBLIC, want(content=b"d".hex() * 32))
            assert rig.puts() == before and rig.data()[str(PUBLIC)]["content_sha256"] == HASH_B

    run(scenario())


def test_the_lease_is_looked_at_again_right_before_the_write(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            calls = {"n": 0}

            def may_write() -> bool:
                calls["n"] += 1
                return calls["n"] <= 1  # true at the start of the attempt, false at the write

            ledger = await rig.ledger(may_write=may_write)
            with pytest.raises(NotLeader):
                await ledger.allocate(PUBLIC, want())
            assert rig.puts() == 0

    run(scenario())


def test_trigger_hello_a_node_ahead_of_the_entry_starts_a_new_epoch_above_it(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.put_entry(PUBLIC, epoch=3, generation=2)
            ledger = await rig.ledger()
            reported = Revision(int(NOW) + 40, 6, HASH_A)
            assert ledger.observe(PUBLIC, reported, "hello")
            entry = await ledger.allocate(PUBLIC, want(), reported)
            assert (entry.epoch, entry.generation) == (int(NOW) + 41, 1)
            assert 'gateway_controller_ledger_behind_nodes_total{trigger="hello"} 1' in rig.metrics.render()

    run(scenario())


def test_a_node_that_is_not_ahead_is_no_trigger(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.put_entry(PUBLIC, epoch=5, generation=5)
            ledger = await rig.ledger()
            for reported in (Revision(5, 5, HASH_A), Revision(5, 4, HASH_B), Revision(4, 9, HASH_A), Revision(5, 5, "")):
                assert not ledger.observe(PUBLIC, reported, "hello"), reported
            assert ledger.observe(PUBLIC, Revision(5, 5, HASH_B), "hello")  # the same revision with other content
            assert ledger.observe(PUBLIC, Revision(5, 6, HASH_A), "hello") and ledger.observe(PUBLIC, Revision(6, 1, HASH_A), "hello")

    run(scenario())


def test_trigger_conflict_a_reset_while_the_leader_runs_is_found_when_its_next_write_conflicts(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            ledger = await rig.ledger()
            await ledger.allocate(PUBLIC, want())
            await ledger.allocate(PUBLIC, want(content=HASH_B))  # epoch E, generation 2
            for stale in ("deleted", "restored"):
                obj = rig.fake.get_object(CONFIG_MAPS, NS, NAME)
                obj["data"] = {}
                rig.fake.apply(CONFIG_MAPS, obj)
                if stale == "restored":
                    rig.put_entry(PUBLIC, epoch=int(NOW), generation=1, content_sha256=HASH_A)
                entry = await ledger.allocate(PUBLIC, want(content=HASH_A if stale == "deleted" else HASH_B, secrets=SECRETS_B if stale == "deleted" else ""))
                assert entry.generation == 1 and entry.epoch >= int(NOW) + 1, stale
            assert 'gateway_controller_ledger_behind_nodes_total{trigger="conflict"} 2' in rig.metrics.render()

    run(scenario())


def test_trigger_nack_a_stale_nack_names_the_revision_the_node_holds(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            ledger = await rig.ledger()
            first = await ledger.allocate(PUBLIC, want())
            # The ledger is reset behind the leader's back and the leader does not know yet.
            obj = rig.fake.get_object(CONFIG_MAPS, NS, NAME)
            obj["data"] = {}
            rig.fake.apply(CONFIG_MAPS, obj)
            rig.put_entry(PUBLIC, epoch=first.epoch - 100, generation=1)
            await ledger.load()
            assert ledger.observe(PUBLIC, first.revision, "nack")
            entry = await ledger.allocate(PUBLIC, want(), None)
            assert entry.epoch == first.epoch + 1 and entry.generation == 1
            assert 'gateway_controller_ledger_behind_nodes_total{trigger="nack"} 1' in rig.metrics.render()

    run(scenario())


def test_a_clock_that_stepped_back_by_more_than_a_day_refuses_recovery_and_fence_sets_the_epoch(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.put_entry(PUBLIC, epoch=3, generation=1)
            ledger = await rig.ledger()
            reported = Revision(int(NOW) + 3 * ONE_DAY, 2, HASH_A)
            assert ledger.observe(PUBLIC, reported, "hello")
            with pytest.raises(EpochBound):
                await ledger.allocate(PUBLIC, want(), reported)
            operator = await rig.ledger(may_write=lambda: True)
            fenced = await operator.fence(PUBLIC, reported.epoch + 1, (NS, "public"))
            assert (fenced.epoch, fenced.generation, fenced.content_sha256) == (reported.epoch + 1, 1, "")
            with pytest.raises(ValueError):
                await operator.fence(PUBLIC, fenced.epoch, (NS, "public"))
            # The running leader meets the fence at its next write and numbers on from it.
            entry = await ledger.allocate(PUBLIC, want(content=HASH_B))
            assert (entry.epoch, entry.generation) == (fenced.epoch, 2)

    run(scenario())


def test_a_reported_epoch_more_than_a_day_above_the_clock_is_refused_when_the_set_is_new(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            ledger = await rig.ledger()
            with pytest.raises(EpochBound):
                await ledger.allocate(PUBLIC, want(), Revision(int(NOW) + 3 * ONE_DAY, 1, HASH_A))
            assert str(PUBLIC) not in rig.data(), "nothing was written"
            with pytest.raises(EpochBound):
                await ledger.allocate(PUBLIC, want(), Revision(2**63 - 1, 1, HASH_A))
            assert (await ledger.allocate(PUBLIC, want())).epoch == int(NOW), "without the node that reported it, the set is served"

    run(scenario())


def test_an_absurd_epoch_is_counted_and_not_remembered_so_a_node_that_left_does_not_block_the_set(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.put_entry(PUBLIC, epoch=3, generation=1)
            ledger = await rig.ledger()
            assert ledger.observe(PUBLIC, Revision(int(NOW) + 3 * ONE_DAY, 2, HASH_A), "hello")
            assert 'gateway_controller_ledger_behind_nodes_total{trigger="hello"} 1' in rig.metrics.render()
            entry = await ledger.allocate(PUBLIC, want())
            assert (entry.epoch, entry.generation) == (3, 1), "no recovery was started"

    run(scenario())


def test_fence_refuses_an_epoch_outside_what_a_node_takes_and_writes_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            operator = await rig.ledger(may_write=lambda: True)
            for epoch in (0, -1, MAX_EPOCH + 1):
                with pytest.raises(ValueError, match="between 1 and"):
                    await operator.fence(PUBLIC, epoch, (NS, "public"))
            assert str(PUBLIC) not in rig.data() and rig.puts() == 0
            assert (await operator.fence(PUBLIC, MAX_EPOCH, (NS, "public"))).epoch == MAX_EPOCH

    run(scenario())


def test_an_entry_above_the_epoch_cap_is_corrupt_and_fence_replaces_it(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.put_entry(PUBLIC, epoch=MAX_EPOCH + 1)
            ledger = await rig.ledger()
            assert ledger.corrupt(PUBLIC)
            with pytest.raises(LedgerCorrupt):
                await ledger.allocate(PUBLIC, want())
            operator = await rig.ledger(may_write=lambda: True)
            await operator.fence(PUBLIC, 9, (NS, "public"))
            assert rig.data()[str(PUBLIC)]["epoch"] == 9

    run(scenario())


def test_a_corrupt_entry_blocks_that_set_only_and_fence_replaces_it(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            obj = rig.fake.get_object(CONFIG_MAPS, NS, NAME)
            obj["data"] = {str(PUBLIC): "{not json", "readme": "free text"}
            rig.fake.apply(CONFIG_MAPS, obj)
            ledger = await rig.ledger()
            assert ledger.corrupt(PUBLIC)
            with pytest.raises(LedgerCorrupt):
                await ledger.allocate(PUBLIC, want())
            assert (await ledger.allocate(OTHER, want(name="other"))).generation == 1
            operator = await rig.ledger(may_write=lambda: True)
            await operator.fence(PUBLIC, 9, (NS, "public"))
            assert rig.data()[str(PUBLIC)]["epoch"] == 9 and rig.fake.get_object(CONFIG_MAPS, NS, NAME)["data"]["readme"] == "free text"

    run(scenario())


@pytest.mark.parametrize(
    "change",
    [{"v": 2}, {"owner": "control-plane"}, {"epoch": 0}, {"epoch": 2**63}, {"generation": "1"}, {"content_sha256": "xyz"}, {"gateway": {}}, {"lease_seconds": -1}, {"updated_at": 5}],
)
def test_an_entry_that_is_not_version_one_is_corrupt(change: dict[str, Any]) -> None:
    good = {
        "v": 1, "owner": "kubernetes", "installation": MINE, "cluster_id": "c", "gateway": {"namespace": "n", "name": "g", "uid": "u"},
        "epoch": 5, "generation": 1, "content_sha256": HASH_A, "secrets_sha256": "", "lease_seconds": 60, "updated_at": "t",
    }  # fmt: skip
    assert Entry.parse(json.dumps(good)).epoch == 5
    with pytest.raises(LedgerCorrupt):
        Entry.parse(json.dumps({**good, **change}))
    with pytest.raises(LedgerCorrupt):
        Entry.parse(None)


@pytest.mark.parametrize("text", ["[" * 200_000, '{"gateway":' * 100_000, "[" * 50_000 + "]" * 50_000])
def test_a_value_nested_too_deep_is_a_corrupt_entry(text: str) -> None:
    with pytest.raises(LedgerCorrupt):
        Entry.parse(text)


def test_a_too_deep_value_under_one_key_blocks_that_set_only_and_the_ledger_still_loads(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.put_entry(OTHER)
            obj = rig.fake.get_object(CONFIG_MAPS, NS, NAME)
            obj["data"][str(PUBLIC)] = "[" * 200_000
            rig.fake.apply(CONFIG_MAPS, obj)
            ledger = await rig.ledger()
            assert ledger.corrupt(PUBLIC) and not ledger.corrupt(OTHER) and ledger.entry(OTHER) is not None
            with pytest.raises(LedgerCorrupt):
                await ledger.allocate(PUBLIC, want())

    run(scenario())


def test_an_entry_of_another_installation_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.put_entry(PUBLIC, installation="other-system/zaaf-gracia-controller")
            ledger = await rig.ledger()
            with pytest.raises(ForeignEntry):
                await ledger.allocate(PUBLIC, want())

    run(scenario())


def test_a_failed_reread_after_a_conflict_is_retried_by_the_next_call(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            one, two = await rig.ledger(), await rig.ledger()
            await one.allocate(PUBLIC, want())
            await two.load()
            await one.allocate(PUBLIC, want(content=HASH_B))  # generation 2; two still holds generation 1
            rig.fake.fail("GET", PUT, 500, "InternalError", count=8)  # the reread after the conflict fails
            with pytest.raises(LedgerUnavailable):
                await two.allocate(PUBLIC, want(content=b"d".hex() * 32))
            assert not two.loaded
            rig.fake.injections.clear()
            entry = await two.allocate(PUBLIC, want(content=b"d".hex() * 32))
            assert two.loaded and entry.generation == 3 and rig.data()[str(PUBLIC)]["generation"] == 3

    run(scenario())


def test_a_ledger_that_was_never_read_still_says_so_and_a_deposed_leader_does_not_read(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            fresh = await rig.ledger(load=False)
            gets = len(rig.fake.seen("GET"))
            with pytest.raises(LedgerUnavailable, match="has not been read"):
                await fresh.allocate(PUBLIC, want())
            assert len(rig.fake.seen("GET")) == gets
            ledger = await rig.ledger()
            rig.fake.fail("GET", PUT, 500, "InternalError", count=8)
            with pytest.raises(LedgerUnavailable):
                await ledger.load()
            rig.fake.injections.clear()
            rig.leader = False
            gets = len(rig.fake.seen("GET"))
            with pytest.raises(NotLeader):
                await ledger.allocate(PUBLIC, want())
            assert len(rig.fake.seen("GET")) == gets and not ledger.loaded

    run(scenario())


def test_a_missing_or_unreadable_configmap_is_unavailable_and_the_ledger_is_not_created(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.fake.remove(CONFIG_MAPS, NS, NAME)
            ledger = await rig.ledger(load=False)
            with pytest.raises(LedgerUnavailable):
                await ledger.load()
            with pytest.raises(LedgerUnavailable):
                await ledger.allocate(PUBLIC, want())
            assert not [r for r in rig.fake.seen("POST")] and not ledger.loaded

    run(scenario())


def test_the_configmap_size_limit_is_enforced_before_the_write(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            obj = rig.fake.get_object(CONFIG_MAPS, NS, NAME)
            obj["data"] = {"filler": "x" * 1_048_300}
            rig.fake.apply(CONFIG_MAPS, obj)
            ledger = await rig.ledger()
            with pytest.raises(LedgerFull):
                await ledger.allocate(PUBLIC, want())
            assert rig.puts() == 0

    run(scenario())


def test_two_hundred_sets_fit_well_inside_the_configmap(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            ledger = await rig.ledger()
            for index in range(200):
                await ledger.allocate(set_id_for("test-eu1", NS, f"gateway-{index:03d}"), want(name=f"gateway-{index:03d}"))
            data = rig.fake.get_object(CONFIG_MAPS, NS, NAME)["data"]
            assert len(data) == 200 and sum(len(k) + len(v) for k, v in data.items()) < 120_000

    run(scenario())


def test_collect_leaves_the_entries_of_another_installation_or_cluster_alone(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.put_entry(OTHER, installation="other-system/zaaf-gracia-controller", retired_at="2020-01-01T00:00:00Z")
            rig.put_entry(UUID(int=7), cluster_id="elsewhere")
            ledger = await rig.ledger()
            await ledger.allocate(PUBLIC, want())
            rig.clock.now += 5 * ONE_DAY
            assert await ledger.collect([PUBLIC]) == 0
            data = rig.data()
            assert str(OTHER) in data and str(UUID(int=7)) in data
            assert "retired_at" not in data[str(UUID(int=7))] and data[str(OTHER)]["retired_at"] == "2020-01-01T00:00:00Z"

    run(scenario())


def test_collect_never_writes_back_an_entry_that_changed_while_it_ran(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            leader = await rig.ledger()
            await leader.allocate(PUBLIC, want(name="public"))
            await leader.allocate(OTHER, want(name="other"))
            first, second = sorted([PUBLIC, OTHER], key=str)  # the order collect visits them in
            operator = await rig.ledger(may_write=lambda: True)  # the `fence` command: its own reader, no Lease
            real_update = leader._api.update
            fenced: list[Any] = []

            async def update(resource: Any, name: str, body: dict[str, Any]) -> Any:
                if not fenced:  # the operator fences the second set while collect writes the first
                    fenced.append(await operator.fence(second, leader.entry(second).epoch + 5, (NS, "x")))  # type: ignore[union-attr]
                return await real_update(resource, name, body)

            leader._api.update = update  # type: ignore[method-assign]
            await leader.collect([])
            stored = rig.data()[str(second)]
            assert (stored["epoch"], stored["generation"]) == (fenced[0].epoch, 1), "the operator's write survives"
            assert "retired_at" not in stored
            await leader.collect([])  # the next pass retires both from what it reads now
            data = rig.data()
            assert data[str(first)]["retired_at"] and data[str(second)]["retired_at"] and data[str(second)]["epoch"] == fenced[0].epoch

    run(scenario())


def test_a_retired_set_keeps_its_entry_for_the_retention_and_a_returning_gateway_continues_it(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            ledger = await rig.ledger()
            first = await ledger.allocate(PUBLIC, want())
            await ledger.allocate(OTHER, want(name="other"))
            assert await ledger.collect([OTHER]) == 0 and rig.data()[str(PUBLIC)]["retired_at"]
            rig.clock.now += ONE_DAY - 60
            assert await ledger.collect([OTHER]) == 0 and str(PUBLIC) in rig.data()
            back = await ledger.allocate(PUBLIC, want())
            assert (back.epoch, back.generation) == (first.epoch, first.generation) and "retired_at" not in rig.data()[str(PUBLIC)]
            await ledger.collect([OTHER])
            rig.clock.now += ONE_DAY + 1
            assert await ledger.collect([OTHER]) == 1
            assert str(PUBLIC) not in rig.data() and str(OTHER) in rig.data()
            assert (await ledger.allocate(PUBLIC, want())).epoch >= int(rig.clock.now)  # a late return starts a new, higher epoch

    run(scenario())


def test_unload_forgets_what_was_read_and_a_replica_that_stopped_leading_writes_nothing_from_it(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            ledger = await rig.ledger()
            await ledger.allocate(PUBLIC, want())
            ledger.unload()
            assert not ledger.loaded and ledger.entries() == {} and ledger.entry(PUBLIC) is None
            with pytest.raises(LedgerUnavailable):
                await ledger.allocate(PUBLIC, want(HASH_B))
            assert rig.data()[str(PUBLIC)]["content_sha256"] == HASH_A

    run(scenario())


def test_reload_reads_the_ledger_again_even_when_it_looks_loaded_and_waits_for_a_writer(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            ledger = await rig.ledger()
            rig.put_entry(PUBLIC, epoch=int(NOW) + 7)  # changed behind the ledger's back
            assert ledger.loaded and ledger.entry(PUBLIC) is None
            async with ledger._lock:
                waiting = asyncio.create_task(ledger.reload())
                await asyncio.sleep(0.05)
                assert not waiting.done(), "the read waits for a write that is under way"
            await waiting
            entry = ledger.entry(PUBLIC)
            assert ledger.loaded and entry is not None and entry.epoch == int(NOW) + 7

    run(scenario())
