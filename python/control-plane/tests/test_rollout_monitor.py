"""The rollout monitor (C3 spec §4.3, §4.4, §9): the gate and the soak on an injected clock, automatic
halt, block and promotion with their audit rows, against real PostgreSQL 17; then end to end through
a running distributor with fake nodes."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID

import psycopg
import pytest
from conftest import RunningDistributor, execute, insert_set, publish_document, register_node, rows, seed_secret
from fake_node import GATEWAYD_CAPABILITIES, FakeNode, apply_result, hello

from gateway_control.distributor import outbox_consumer, rollout_monitor
from gateway_control.distributor.identity import PeerIdentity
from gateway_control.distributor.plan_cache import SetPlan, SetSnapshot, load_plan
from gateway_control.distributor.rollout_monitor import RolloutMonitor
from gateway_control.distributor.sessions import Session, SessionRegistry
from gateway_control.problems import Problem
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.store import rollouts as rollouts_store
from gateway_control.store.drafts import canonical_bytes
from gateway_control.store.pool import Database

DOCUMENT: dict[str, Any] = {"apiVersion": "gateway.example.org/v1alpha1", "kind": "GatewayConfig", "spec": {"routes": []}}
T0 = dt.datetime(2026, 12, 15, 10, 0, tzinfo=dt.UTC)


def doc(n: int) -> dict[str, Any]:
    return {**DOCUMENT, "metadata": {"name": f"gen-{n}"}}


def sha(n: int) -> bytes:
    return hashlib.sha256(canonical_bytes(doc(n))).digest()


class Harness:
    """A `RolloutMonitor` on a private event loop, with a clock the test sets."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.now = T0
        self.wakes = 0
        self.loop = asyncio.new_event_loop()
        self.db = Database(dsn, min_size=1, max_size=2)
        self.loop.run_until_complete(self.db.open())
        self.sessions = SessionRegistry()
        self.plans: dict[UUID, SetPlan] = {}
        self.monitor = RolloutMonitor(self.db, self.sessions, self.plans, self._wake, clock=lambda: self.now)

    def _wake(self) -> None:
        self.wakes += 1

    def at(self, seconds: float, set_id: str) -> None:
        """Evaluates the set at T0 + `seconds`."""
        self.now = T0 + dt.timedelta(seconds=seconds)
        self.loop.run_until_complete(self.monitor.evaluate_set(UUID(set_id)))

    def load_plan(self, set_id: str) -> None:
        async def load() -> SetPlan | None:
            async with self.db.connection() as conn, conn.transaction():
                return await load_plan(conn, UUID(set_id))

        found = self.loop.run_until_complete(load())
        assert found is not None
        self.plans[UUID(set_id)] = found

    def close(self) -> None:
        self.loop.run_until_complete(self.db.close())
        self.loop.close()


@pytest.fixture
def harness(database: str) -> Iterator[Harness]:
    made = Harness(database)
    yield made
    made.close()


@pytest.fixture
def payments(database: str) -> str:
    """Canary edge-a and default edge-b; generation 1 promoted, generation 2 in canary (soak 300)."""
    set_id = insert_set(database, "payments")
    register_node(database, "edge-a", set_id)
    register_node(database, "edge-b", set_id)
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-a",))
    return set_id


def status(database: str, node_id: str, *, active: int | None, result: str | None = None, errors: list[dict[str, str]] | None = None,
           connected: bool = True, epoch: int = 1, seen_seconds_ago: int = 0) -> None:
    execute(
        database,
        """INSERT INTO node_status (node_id, connected, last_seen_at, active_epoch, active_generation, active_sha256,
                                    last_result, last_result_epoch, last_result_generation, last_result_at, last_errors)
           VALUES (%s, %s, now() - make_interval(secs => %s), %s, %s, %s, %s, %s, %s, now(), %s)
           ON CONFLICT (node_id) DO UPDATE SET connected = EXCLUDED.connected, last_seen_at = EXCLUDED.last_seen_at,
               active_epoch = EXCLUDED.active_epoch, active_generation = EXCLUDED.active_generation,
               active_sha256 = EXCLUDED.active_sha256, last_result = EXCLUDED.last_result,
               last_result_epoch = EXCLUDED.last_result_epoch, last_result_generation = EXCLUDED.last_result_generation,
               last_errors = EXCLUDED.last_errors""",
        (node_id, connected, seen_seconds_ago, epoch if active else None, active, sha(active) if active else None, result,
         epoch if result else None, 2 if result else None, json.dumps(errors or [])),
    )


def rollout(database: str, generation: int = 2) -> tuple[Any, ...]:
    [row] = rows(database, "SELECT state, gate_since, version, halt_reason, promoted_by, halted_by FROM rollouts WHERE target_generation = %s",
                 (generation,))
    return tuple(row)


def audit(database: str) -> list[tuple[Any, ...]]:
    return rows(database, "SELECT actor, role, action, result, details FROM audit_log WHERE action LIKE 'rollout.%%' ORDER BY id")


def test_the_soak_promotes_after_the_gate_held_300_seconds(harness: Harness, database: str, payments: str) -> None:
    harness.at(0, payments)
    assert rollout(database)[:2] == ("canary", None), "edge-a has not applied the target"
    status(database, "edge-a", active=2, result="ack")
    harness.at(10, payments)
    assert rollout(database)[:3] == ("canary", T0 + dt.timedelta(seconds=10), 1), "the gate opened; the ETag does not move"
    harness.at(309, payments)
    assert rollout(database)[:2] == ("canary", T0 + dt.timedelta(seconds=10))
    assert harness.wakes == 0
    harness.at(310, payments)
    state, _, version, _, promoted_by, _ = rollout(database)
    assert (state, version, promoted_by) == ("promoted", 2, "system:distributor")
    assert harness.wakes == 1
    [(actor, role, action, result, details)] = audit(database)
    assert (actor, role, action, result) == ("system:distributor", None, "rollout.promote", "ok")
    assert details == {"rollout_id": details["rollout_id"], "generation": 2, "automatic": True, "previous_state": "canary", "state": "promoted"}
    [(request_id,)] = rows(database, "SELECT request_id FROM audit_log WHERE action = 'rollout.promote'")
    assert request_id.version == 4


def test_a_disconnect_a_stale_heartbeat_or_a_fence_restarts_the_soak(harness: Harness, database: str, payments: str) -> None:
    status(database, "edge-a", active=2, result="ack")
    harness.at(0, payments)
    status(database, "edge-a", active=2, result="ack", connected=False)
    harness.at(100, payments)
    assert rollout(database)[:2] == ("canary", None)
    status(database, "edge-a", active=2, result="ack")
    harness.at(200, payments)
    assert rollout(database)[1] == T0 + dt.timedelta(seconds=200)
    status(database, "edge-a", active=2, result="ack", seen_seconds_ago=91)  # the 90 s rule
    harness.at(250, payments)
    assert rollout(database)[1] is None
    status(database, "edge-a", active=2, result="ack")
    harness.at(260, payments)
    execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (payments,))
    harness.at(270, payments)
    assert rollout(database)[1] is None, "the node runs the target at the old epoch"
    status(database, "edge-a", active=2, result="ack", epoch=2)
    harness.at(280, payments)
    harness.at(579, payments)
    assert rollout(database)[0] == "canary"
    harness.at(580, payments)
    assert rollout(database)[0] == "promoted"


def test_a_blocked_rollout_with_no_soak_returns_to_canary_before_it_is_promoted(
    harness: Harness, database: str, instant: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """§4.3 promotes automatically only from `canary`: blocked -> canary (logged), then canary -> promoted."""
    status(database, "edge-a", active=1, result="nack", errors=[{"code": "RESTART_REQUIRED", "pointer": "", "message": "m"}])
    harness.at(0, instant)
    assert rollout(database)[:3] == ("blocked", None, 2)
    status(database, "edge-a", active=2, result="ack")  # the restarted node applied it
    harness.at(1, instant)
    assert rollout(database)[:3] == ("canary", T0 + dt.timedelta(seconds=1), 3)
    assert audit(database) == [], "nothing was promoted yet"
    harness.at(2, instant)
    assert rollout(database)[0] == "promoted"
    [(actor, _, action, _, details)] = audit(database)
    assert (actor, action, details["previous_state"], details["state"]) == ("system:distributor", "rollout.promote", "canary", "promoted")
    assert [(x["reason"], x["from"], x["to"]) for x in logged(capsys, "rollout_state")] == [
        ("restart_required", "canary", "blocked"),
        ("restart_done", "blocked", "canary"),
        ("soak_elapsed", "canary", "promoted"),
    ]


def test_a_permanent_nack_halts_and_is_audited(harness: Harness, database: str, payments: str) -> None:
    errors = [{"code": "ROUTE_INVALID", "pointer": "/spec/routes/0", "message": "m"}, {"code": "TLS_FILE", "pointer": "/spec/listeners/0", "message": "m"}]
    status(database, "edge-a", active=1, result="nack", errors=errors)
    harness.at(0, payments)
    state, gate_since, version, halt_reason, _, halted_by = rollout(database)
    assert (state, gate_since, version, halted_by) == ("halted", None, 2, "system:distributor")
    assert halt_reason == [
        {"node_id": "edge-a", "code": "ROUTE_INVALID", "pointer": "/spec/routes/0"},
        {"node_id": "edge-a", "code": "TLS_FILE", "pointer": "/spec/listeners/0"},
    ]
    [(actor, _, action, _, details)] = audit(database)
    assert (actor, action) == ("system:distributor", "rollout.halt")
    assert {k: details[k] for k in ("automatic", "node_id", "error_codes", "previous_state", "state")} == {
        "automatic": True, "node_id": "edge-a", "error_codes": ["ROUTE_INVALID", "TLS_FILE"], "previous_state": "canary", "state": "halted",
    }
    harness.at(1000, payments)
    assert rollout(database)[0] == "halted", "a halted rollout waits for a person"


def test_temporary_nacks_change_nothing_and_restart_required_blocks(harness: Harness, database: str, payments: str) -> None:
    status(database, "edge-a", active=1, result="nack", errors=[{"code": "RELOAD_BUSY", "pointer": "", "message": "m"}])
    harness.at(0, payments)
    assert rollout(database)[:3] == ("canary", None, 1)
    status(database, "edge-a", active=1, result="nack",
           errors=[{"code": "RESTART_REQUIRED", "pointer": "/spec/listeners/0/address", "message": "m"}, {"code": "NOT_READY", "pointer": "", "message": "m"}])
    harness.at(10, payments)
    assert rollout(database)[:3] == ("blocked", None, 2)
    assert audit(database) == [], "blocked is logged, not audited"
    status(database, "edge-a", active=2, result="ack")  # the restarted node applied it
    harness.at(20, payments)
    assert rollout(database)[:3] == ("canary", T0 + dt.timedelta(seconds=20), 3)
    status(database, "edge-a", active=1, result="nack",
           errors=[{"code": "RESTART_REQUIRED", "pointer": "", "message": "m"}, {"code": "ROUTE_INVALID", "pointer": "/r", "message": "m"}])
    harness.at(30, payments)
    assert rollout(database)[0] == "halted", "RESTART_REQUIRED with a permanent code is permanent"


def test_an_incompatible_cohort_node_halts_with_capability_missing(harness: Harness, database: str) -> None:
    set_id = insert_set(database, "orders")
    register_node(database, "edge-a", set_id)
    publish_document(database, set_id, doc(1), max_stale_seconds=1800, cohort=("edge-a",))
    harness.load_plan(set_id)
    peer = PeerIdentity(node_id="edge-a", serial="ab", not_after=T0 + dt.timedelta(days=1))
    # A C2 node: every gatewayd capability but the one the limit needs.
    c2 = tuple(name for name in GATEWAYD_CAPABILITIES if name != "managed_staleness")
    harness.sessions.add(Session("edge-a", UUID(set_id), peer, hello("edge-a", capabilities=c2).hello, "ipv4:127.0.0.1:1"))
    harness.at(0, set_id)
    [(state, halt_reason)] = rows(database, "SELECT state, halt_reason FROM rollouts")
    assert (state, halt_reason) == ("halted", [{"node_id": "edge-a", "code": "CAPABILITY_MISSING", "pointer": ""}])
    [(_, _, _, _, details)] = audit(database)
    assert (details["node_id"], details["error_codes"]) == ("edge-a", ["CAPABILITY_MISSING"])


def test_a_cohort_with_no_registered_member_left_is_halted_not_promoted(
    harness: Harness, database: str, payments: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """I3: the only canary was deleted (or replaced under a new id, which is not in the frozen cohort):
    no node ran the target, so the soak must not promote it. The halt is automatic and audited."""
    status(database, "edge-a", active=2, result="ack")
    harness.at(0, payments)  # the gate opens, as it would
    execute(database, "DELETE FROM node_identities WHERE node_id = 'edge-a'")
    register_node(database, "edge-new", payments)  # a replacement: not in this rollout's cohort
    harness.at(400, payments)
    state, gate_since, version, halt_reason, promoted_by, halted_by = rollout(database)
    assert (state, gate_since, version, promoted_by, halted_by) == ("halted", None, 2, None, "system:distributor")
    assert halt_reason == [{"node_id": None, "code": "COHORT_LOST", "pointer": ""}]
    [(actor, role, action, result, details)] = audit(database)
    assert (actor, role, action, result) == ("system:distributor", None, "rollout.halt", "ok")
    assert details == {
        "rollout_id": details["rollout_id"], "generation": 2, "automatic": True, "error_codes": ["COHORT_LOST"],
        "previous_state": "canary", "state": "halted",
    }  # the audit row drops nulls: no node_id
    assert [(x["reason"], x["from"], x["to"]) for x in logged(capsys, "rollout_state")] == [("cohort_lost", "canary", "halted")]
    assert harness.wakes == 1
    harness.at(100000, payments)
    assert rollout(database)[0] == "halted", "a halted rollout waits for a person (promote or publish)"


def test_a_set_with_no_canary_node_is_unaffected_by_the_cohort_rule(harness: Harness, database: str) -> None:
    """An empty cohort by design is created `promoted` at once; the monitor never evaluates it."""
    set_id = insert_set(database, "plain")
    register_node(database, "edge-x", set_id)
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2))
    harness.at(100000, set_id)
    assert rows(database, "SELECT state, cardinality(cohort) FROM rollouts ORDER BY target_generation") == [("promoted", 0), ("promoted", 0)]
    assert audit(database) == []


def test_a_locked_rollout_is_skipped(harness: Harness, database: str, payments: str, capsys: pytest.CaptureFixture[str]) -> None:
    status(database, "edge-a", active=2, result="ack")
    harness.monitor.lock_timeout = "100ms"  # the spec's 5 s, shortened for the test
    with psycopg.connect(database) as holder:
        holder.execute("SELECT 1 FROM rollouts WHERE target_generation = 2 FOR UPDATE")
        harness.at(0, payments)
        holder.rollback()
    assert rollout(database)[:2] == ("canary", None)
    assert harness.wakes == 0
    [line] = [json.loads(x) for x in capsys.readouterr().err.splitlines() if "rollout_evaluation_skipped" in x]
    assert (line["level"], line["reason"], line["set_id"]) == ("warn", "rollout_locked", payments)
    harness.at(1, payments)
    assert rollout(database)[1] == T0 + dt.timedelta(seconds=1), "the next evaluation takes the row"


# --- concurrency: the monitor against manual transitions, supersede, itself ----------------------


@pytest.fixture
def instant(database: str) -> str:
    """Like `payments`, with a soak of 0: one evaluation with the gate holding promotes."""
    set_id = insert_set(database, "payments")
    register_node(database, "edge-a", set_id)
    register_node(database, "edge-b", set_id)
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-a",), soak_seconds=0)
    return set_id


def open_rollout_id(database: str, generation: int = 2) -> str:
    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts WHERE target_generation = %s", (generation,))
    return str(rollout_id)


def states(database: str) -> list[str]:
    return [state for (state,) in rows(database, "SELECT state FROM rollouts ORDER BY target_generation")]


def automatic_audit(database: str) -> list[tuple[Any, ...]]:
    return rows(database, "SELECT action FROM audit_log WHERE actor = 'system:distributor' ORDER BY id")


def manual_halt(database: str, set_id: str) -> None:
    execute(database, "UPDATE rollouts SET state = 'halted', version = version + 1, halted_by = 'pub' WHERE target_generation = 2")


def manual_promote(database: str, set_id: str) -> None:
    execute(
        database,
        """UPDATE rollouts SET state = 'promoted', version = version + 1, promoted_by = 'root', promoted_at = now(), ended_at = now()
           WHERE target_generation = 2""",
    )


def supersede(database: str, set_id: str) -> None:
    publish_document(database, set_id, doc(3), cohort=("edge-a",))


@pytest.mark.parametrize(
    ("change", "after"),
    [
        (manual_halt, ["promoted", "halted"]),
        (manual_promote, ["promoted", "promoted"]),
        (supersede, ["promoted", "superseded", "canary"]),
    ],
    ids=["halt", "promote", "supersede"],
)
def test_a_change_committed_after_the_rollout_was_listed_is_respected(
    harness: Harness, database: str, instant: str, monkeypatch: pytest.MonkeyPatch, change: Callable[[str, str], None], after: list[str]
) -> None:
    """The monitor listed the rollout as open; another transaction changes it before the monitor takes
    its row lock. The monitor reads the row again under the lock: it must neither promote a halted
    rollout nor halt a superseded one, and it writes nothing."""
    status(database, "edge-a", active=2, result="ack")
    real_lock = rollouts_store.lock

    async def lock_after_the_change(conn: Any, set_id: UUID, rollout_id: UUID) -> Any:
        change(database, instant)
        return await real_lock(conn, set_id, rollout_id)

    monkeypatch.setattr(rollouts_store, "lock", lock_after_the_change)
    harness.at(0, instant)
    assert states(database) == after
    assert automatic_audit(database) == []
    assert harness.wakes == 0
    assert rows(database, "SELECT gate_since FROM rollouts WHERE target_generation = 2") == [(None,)]


def test_the_monitor_waits_for_a_row_held_by_a_manual_halt_and_then_leaves_it_alone(harness: Harness, database: str, instant: str) -> None:
    """The halt holds the row (uncommitted) while the monitor, whose gate would promote, waits on it."""
    status(database, "edge-a", active=2, result="ack")
    with psycopg.connect(database) as holder:
        holder.execute("UPDATE rollouts SET state = 'halted', version = version + 1, halted_by = 'pub' WHERE target_generation = 2")
        task = harness.loop.create_task(harness.monitor.evaluate(UUID(instant), UUID(open_rollout_id(database))))

        def waiting() -> bool:
            harness.loop.run_until_complete(asyncio.sleep(0.01))
            # Backends of this database that wait for a lock on a `FOR UPDATE` query (not this check itself).
            [(count,)] = rows(
                database,
                """SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()
                   AND wait_event_type = 'Lock' AND query LIKE '%%FOR UPDATE%%'""",
            )
            return int(count) >= 1

        wait_until(waiting)
        assert not task.done()
        holder.commit()
    harness.loop.run_until_complete(task)
    assert states(database) == ["promoted", "halted"]
    assert automatic_audit(database) == []
    assert harness.wakes == 0


def test_two_monitors_promote_a_rollout_once(harness: Harness, database: str, instant: str) -> None:
    status(database, "edge-a", active=2, result="ack")
    other_wakes: list[int] = []
    other = RolloutMonitor(harness.db, harness.sessions, harness.plans, lambda: other_wakes.append(1), clock=lambda: harness.now)
    ids = (UUID(instant), UUID(open_rollout_id(database)))

    async def both() -> None:
        await asyncio.gather(harness.monitor.evaluate(*ids), other.evaluate(*ids))

    harness.loop.run_until_complete(both())
    assert states(database) == ["promoted", "promoted"]
    assert automatic_audit(database) == [("rollout.promote",)]
    assert rows(database, "SELECT version FROM rollouts WHERE target_generation = 2") == [(2,)]
    assert harness.wakes + len(other_wakes) == 1


def test_a_guarded_update_that_matches_nothing_rolls_the_evaluation_back(
    harness: Harness, database: str, instant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    status(database, "edge-a", active=2, result="ack")
    real_promote = rollouts_store.promote

    async def wrong_expectation(conn: Any, set_id: UUID, rollout_id: UUID, actor: str, expected: Any) -> Any:
        return await real_promote(conn, set_id, rollout_id, actor, {"halted"})

    monkeypatch.setattr(rollouts_store, "promote", wrong_expectation)
    with pytest.raises(rollouts_store.RolloutNotUpdated):
        harness.at(0, instant)
    assert rollout(database)[:3] == ("canary", None, 1)
    assert automatic_audit(database) == []
    assert harness.wakes == 0


def test_a_failed_audit_write_rolls_the_promotion_back(
    harness: Harness, database: str, instant: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    status(database, "edge-a", active=2, result="ack")

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise psycopg.errors.DataError("audit")

    monkeypatch.setattr(rollout_monitor, "write", broken)
    with pytest.raises(psycopg.errors.DataError):
        harness.at(0, instant)
    assert rollout(database)[:3] == ("canary", None, 1), "state and audit commit together or not at all"
    assert harness.wakes == 0
    assert "rollout_state" not in capsys.readouterr().err
    monkeypatch.undo()
    harness.at(1, instant)
    assert states(database) == ["promoted", "promoted"], "the next evaluation promotes"


def test_the_audit_lists_at_most_20_codes_and_the_halt_reason_all_of_them(harness: Harness, database: str, payments: str) -> None:
    errors = [{"code": f"E{n:02d}", "pointer": f"/p/{n}", "message": "m"} for n in range(25)]
    status(database, "edge-a", active=1, result="nack", errors=errors)
    harness.at(0, payments)
    [(_, _, _, _, details)] = audit(database)
    assert details["error_codes"] == [f"E{n:02d}" for n in range(20)]
    [(reason,)] = rows(database, "SELECT halt_reason FROM rollouts WHERE target_generation = 2")
    assert [entry["code"] for entry in reason] == [f"E{n:02d}" for n in range(25)]


# --- the loop: pokes, ticks, failures -------------------------------------------------------------


def logged(capsys: pytest.CaptureFixture[str], event: str) -> list[dict[str, Any]]:
    return [json.loads(x) for x in capsys.readouterr().err.splitlines() if f'"{event}"' in x]


def test_transitions_and_the_gate_are_logged_with_their_reason(harness: Harness, database: str, payments: str, capsys: pytest.CaptureFixture[str]) -> None:
    status(database, "edge-a", active=2, result="ack")
    harness.at(0, payments)
    status(database, "edge-a", active=2, result="ack", connected=False)
    harness.at(1, payments)
    status(database, "edge-a", active=2, result="ack")
    harness.at(2, payments)
    harness.at(302, payments)
    lines = [json.loads(x) for x in capsys.readouterr().err.splitlines() if '"rollout_gate"' in x or '"rollout_state"' in x]
    rollout_id = open_rollout_id(database)
    assert [(x["event"], x.get("open"), x.get("reason"), x.get("from"), x.get("to")) for x in lines] == [
        ("rollout_gate", True, None, None, None),
        ("rollout_gate", False, None, None, None),
        ("rollout_gate", True, None, None, None),
        ("rollout_state", None, "soak_elapsed", "canary", "promoted"),
    ]
    assert {(x["set_id"], x["rollout_id"]) for x in lines} == {(payments, rollout_id)}


def test_each_halt_and_block_reason_is_logged(harness: Harness, database: str, payments: str, capsys: pytest.CaptureFixture[str]) -> None:
    status(database, "edge-a", active=1, result="nack", errors=[{"code": "RESTART_REQUIRED", "pointer": "", "message": "m"}])
    harness.at(0, payments)
    status(database, "edge-a", active=2, result="ack")
    harness.at(1, payments)
    status(database, "edge-a", active=1, result="nack", errors=[{"code": "ROUTE_INVALID", "pointer": "", "message": "m"}])
    harness.at(2, payments)
    assert [(x["reason"], x["from"], x["to"]) for x in logged(capsys, "rollout_state")] == [
        ("restart_required", "canary", "blocked"),
        ("restart_done", "blocked", "canary"),
        ("nack", "canary", "halted"),
    ]


def test_a_failing_evaluation_is_logged_and_does_not_stop_the_loop(harness: Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    broken, fine = UUID(int=1), UUID(int=2)
    seen: list[UUID] = []

    async def scenario() -> None:
        stop, evaluated = asyncio.Event(), asyncio.Event()

        async def evaluate_set(set_id: UUID) -> None:
            if set_id == broken:
                raise RuntimeError("secret detail from the database")
            seen.append(set_id)
            evaluated.set()

        monkeypatch.setattr(harness.monitor, "evaluate_set", evaluate_set)
        task = asyncio.ensure_future(harness.monitor.run(stop))
        harness.monitor.poke(broken)
        harness.monitor.poke(fine)
        await asyncio.wait_for(evaluated.wait(), 10)
        evaluated.clear()
        harness.monitor.poke(broken)
        harness.monitor.poke(fine)
        await asyncio.wait_for(evaluated.wait(), 10)
        assert not task.done(), "the loop survived two failures"
        stop.set()
        await asyncio.wait_for(task, 10)

    harness.loop.run_until_complete(scenario())
    assert seen == [fine, fine]
    err = capsys.readouterr().err
    assert "secret detail" not in err
    failures = [json.loads(x) for x in err.splitlines() if "rollout_evaluation_failed" in x]
    assert [(f["level"], f["set_id"], f["reason"]) for f in failures] == [("error", str(broken), "RuntimeError")] * 2


def test_pokes_for_one_set_coalesce(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[UUID] = []

    async def scenario() -> None:
        stop = asyncio.Event()

        async def evaluate_set(set_id: UUID) -> None:
            calls.append(set_id)
            stop.set()

        monkeypatch.setattr(harness.monitor, "evaluate_set", evaluate_set)
        for _ in range(3):
            harness.monitor.poke(UUID(int=7))
        await asyncio.wait_for(harness.monitor.run(stop), 10)

    harness.loop.run_until_complete(scenario())
    assert calls == [UUID(int=7)]


def test_the_tick_evaluates_every_open_rollout_and_a_failed_tick_is_retried(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sets = [(UUID(int=3), UUID(int=30)), (UUID(int=4), UUID(int=40))]
    reads: list[tuple[str, ...]] = []
    seen: list[UUID] = []

    async def open_ids(conn: Any, wanted: tuple[str, ...]) -> list[tuple[UUID, UUID]]:
        reads.append(tuple(sorted(wanted)))
        if len(reads) == 1:
            raise psycopg.OperationalError("the database is gone")
        return sets

    async def scenario() -> None:
        stop = asyncio.Event()

        async def evaluate_set(set_id: UUID) -> None:
            seen.append(set_id)
            if len(seen) == 2:
                stop.set()

        monkeypatch.setattr(rollout_monitor, "TICK_SECONDS", 0.01)
        monkeypatch.setattr(rollouts_store, "open_ids", open_ids)
        monkeypatch.setattr(harness.monitor, "evaluate_set", evaluate_set)
        await asyncio.wait_for(harness.monitor.run(stop), 10)

    harness.loop.run_until_complete(scenario())
    assert seen == [UUID(int=3), UUID(int=4)]
    assert reads[0] == ("blocked", "canary"), "halted rollouts wait for a person: never evaluated"
    [failure] = logged(capsys, "rollout_tick_failed")
    assert (failure["level"], failure["reason"]) == ("error", "database_unavailable")


def test_poke_if_cohort_pokes_only_for_a_cohort_node_of_an_evaluated_rollout(make_settings: Callable[..., Any], distributor_section: dict[str, Any]) -> None:
    from gateway_control.distributor.server import Distributor

    set_id = UUID(int=9)
    target = SetSnapshot(set_id, 1, 2, b"x" * 32, b"{}", ())
    peer = PeerIdentity(node_id="edge-a", serial="ab", not_after=T0)

    def session(node_id: str, of: UUID = set_id) -> Session:
        return Session(node_id, of, peer, hello(node_id).hello, "ipv4:127.0.0.1:1")

    def pending(state: str, node_id: str, of: UUID = set_id) -> set[UUID]:
        async def make() -> Distributor:
            return Distributor(make_settings(distributor=distributor_section), listen=False)

        d = asyncio.run(make())
        d.consumer.cache[set_id] = SetPlan(set_id, 1, UUID(int=1), 1, state, frozenset({"edge-a"}), target, None)
        d.poke_if_cohort(session(node_id, of))
        return set(d.monitor._pending)

    assert pending("canary", "edge-a") == {set_id}
    assert pending("blocked", "edge-a") == {set_id}
    assert pending("canary", "edge-b") == set(), "a default node is not in the gate"
    assert pending("halted", "edge-a") == set(), "a halted rollout waits for a person"
    assert pending("promoted", "edge-a") == set()
    assert pending("canary", "edge-a", UUID(int=10)) == set(), "no plan cached for that set"


# --- through a running distributor ---------------------------------------------------------------

Start = Callable[..., RunningDistributor]
Connect = Callable[..., FakeNode]


def wait_until(check: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.05)


def test_an_ack_from_the_canary_promotes_and_reaches_the_others(
    start_distributor: Start, connect_node: Connect, database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Neither the monitor's tick nor the consumer's poll can do the work in this test: the promotion can
    # only come from the poke after the canary's ApplyResult, and its delivery only from the monitor's
    # wake-up. The outcome is the assertion; no wall-clock bound.
    monkeypatch.setattr(rollout_monitor, "TICK_SECONDS", 3600.0)
    monkeypatch.setattr(outbox_consumer, "POLL_SECONDS", 3600.0)
    set_id = insert_set(database, "payments")
    register_node(database, "edge-a", set_id)
    register_node(database, "edge-b", set_id)
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-a",), soak_seconds=0)
    running = start_distributor()
    canary, other = connect_node(running, "edge-a"), connect_node(running, "edge-b")
    target, baseline = canary.snapshot(), other.snapshot()
    assert (target.revision.generation, baseline.revision.generation) == (2, 1)
    other.send(apply_result("edge-b", baseline))
    canary.send(apply_result("edge-a", target))
    assert other.snapshot().revision.generation == 2, "promoted after the ACK, then sent to the others"
    assert rows(database, "SELECT state, promoted_by FROM rollouts WHERE target_generation = 2") == [("promoted", "system:distributor")]


def test_a_permanent_nack_from_the_canary_holds_the_others_on_the_baseline(
    start_distributor: Start, connect_node: Connect, database: str
) -> None:
    set_id = insert_set(database, "payments")
    register_node(database, "edge-a", set_id)
    register_node(database, "edge-b", set_id)
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-a",), soak_seconds=0)
    running = start_distributor()
    canary, other = connect_node(running, "edge-a"), connect_node(running, "edge-b")
    target = canary.snapshot()
    other.send(apply_result("edge-b", other.snapshot()))
    canary.send(apply_result("edge-a", target, ack=False, errors=(pb.ApplyError(code="ROUTE_INVALID", pointer="/spec/routes/0", message="m"),)))
    wait_until(lambda: rows(database, "SELECT state FROM rollouts WHERE target_generation = 2") == [("halted",)])
    other.no_snapshot(1.0)
    assert rows(database, "SELECT details->>'node_id', details->'error_codes' FROM audit_log WHERE action = 'rollout.halt'") == [
        ("edge-a", ["ROUTE_INVALID"])
    ]


def test_a_distributor_restart_restarts_every_soak(start_distributor: Start, database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolates the startup reset (`reset_gates`, in the same transaction as `disconnect_all`). The cohort
    node is registered, connected and runs the target, so the cohort is not empty and the gate would hold
    for ever with the stored `gate_since` of 200 s ago. The monitor's evaluation is disabled (a disconnected
    node would close the gate there too), so only the reset can clear it. The start must clear it and mark
    the node disconnected."""
    monkeypatch.setattr(rollout_monitor, "TICK_SECONDS", 3600.0)

    async def no_evaluation(self: RolloutMonitor, set_id: UUID) -> None:
        return None

    monkeypatch.setattr(RolloutMonitor, "evaluate_set", no_evaluation)
    set_id = insert_set(database, "payments")
    register_node(database, "edge-a", set_id)
    publish_document(database, set_id, doc(1), cohort=("edge-a",))
    status(database, "edge-a", active=1, result="ack", epoch=1)  # connected, on the target (generation 1)
    execute(database, "UPDATE rollouts SET gate_since = now() - interval '200 seconds'")
    assert rows(database, "SELECT gate_since IS NOT NULL FROM rollouts") == [(True,)]
    assert rows(database, "SELECT connected FROM node_status WHERE node_id = 'edge-a'") == [(True,)]
    start_distributor()
    wait_until(lambda: rows(database, "SELECT connected FROM node_status WHERE node_id = 'edge-a'") == [(False,)])
    assert rows(database, "SELECT gate_since IS NULL, state FROM rollouts") == [(True, "canary")]


# --- the loop ends only when it is stopped or cancelled --------------------------------------------


@pytest.mark.parametrize("while_evaluating", [False, True], ids=["idle", "evaluating"])
def test_cancelling_the_monitor_task_is_not_swallowed(harness: Harness, monkeypatch: pytest.MonkeyPatch, while_evaluating: bool) -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        async def evaluate_set(set_id: UUID) -> None:
            started.set()
            await asyncio.Event().wait()  # never returns on its own

        monkeypatch.setattr(harness.monitor, "evaluate_set", evaluate_set)
        task = asyncio.ensure_future(harness.monitor.run(asyncio.Event()))
        if while_evaluating:
            harness.monitor.poke(UUID(int=5))
            await asyncio.wait_for(started.wait(), 10)
        else:
            for _ in range(3):
                await asyncio.sleep(0)  # let it reach its wait
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        assert task.cancelled()

    harness.loop.run_until_complete(scenario())


def test_a_soak_does_not_promote_a_revision_whose_secret_was_revoked(
    harness: Harness, database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """E2 spec 9.6: the nodes of the cohort run the target, but a pinned version was revoked meanwhile:
    the rollout stays in canary until a person acts, and the log names the version."""
    set_id = insert_set(database, "pinned")
    register_node(database, "edge-a", set_id)
    register_node(database, "edge-b", set_id)
    seed_secret(database, set_id, "edge-key", b"fake-key-pem")
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-a",), pins=(("edge-key", 1),))
    status(database, "edge-a", active=2, result="ack")
    harness.at(0, set_id)  # the gate opens
    execute(database, "UPDATE secret_versions SET revoked_at = now(), revoked_by = 'tester' WHERE set_id = %s", (set_id,))
    capsys.readouterr()
    harness.at(400, set_id)  # the soak (300 s) has elapsed
    assert rollout(database)[0] == "canary"
    events = logged(capsys, "rollout_promotion_held")
    assert [(e["secret_id"], e["secret_version"]) for e in events] == [("edge-key", 1)]
    harness.at(401, set_id)
    assert logged(capsys, "rollout_promotion_held") == [], "logged once per rollout, not once per tick"
