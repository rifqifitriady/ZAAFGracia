"""The rollout monitor (C3 spec §4.3, §4.4, §9): gate evaluation, automatic halt, block and promotion.

Each evaluation runs in one transaction per rollout: lock the rollout row (only that row, so it never
deadlocks with publish, rollback, promote or halt: spec §7.1), read the cohort's status, call
`plan.evaluate`, write the new state or gate, the audit row (actor `system:distributor`) and NOTIFY.
It runs for a set when `poke(set_id)` is called (after a cohort node's ApplyResult, stream accept and
close, and after each outbox pass that changed the set's plan) and for every rollout in `canary` or
`blocked` every `TICK_SECONDS`. Pokes coalesce: one worker evaluates the pending sets in turn.

The rollout list is read before the row lock, so what the monitor acts on is what it reads *after* the
lock: a rollout that a manual promote or halt, a publish or a rollback changed in between is seen in
its new state and left alone. Every write is guarded by the state just read (`RolloutNotUpdated` would
mean the lock protocol was broken, and rolls the evaluation back). A row another transaction holds
past `lock_timeout` is skipped (logged); the change holding it NOTIFYs, and the next tick evaluates
the rollout again.

Incompatibility comes from the node's current Hello against the target's required capabilities in
the consumer's cached plan, not from `node_status.compatibility`, which a node outside the target
never gets written. The time comes from an injected clock, so tests drive the soak without waiting.
A failure (a database error, a bug) is logged and never ends the loop; the tick retries.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import psycopg

from gateway_control import plan
from gateway_control.audit import AuditEntry, write
from gateway_control.distributor.plan_cache import SetPlan
from gateway_control.distributor.sessions import SessionRegistry, missing_for
from gateway_control.logs import log
from gateway_control.problems import Problem
from gateway_control.store import epochs as epochs_store
from gateway_control.store import node_status as status_store
from gateway_control.store import outbox as outbox_store
from gateway_control.store import revisions as revisions_store
from gateway_control.store import rollouts as rollouts_store
from gateway_control.store import secrets as secrets_store
from gateway_control.store.pool import Connection, Database

ACTOR = "system:distributor"
TICK_SECONDS = 5.0
MAX_ERROR_CODES = 20
LOCK_TIMEOUT = "5s"


def utc_now() -> datetime:
    return datetime.now(UTC)


class _RowBusy(Exception):
    """The rollout row stayed locked by another transaction for `lock_timeout`: skip it."""


def _failure(error: Exception) -> str:
    """What to log of an error: its class, or a problem's code; never a message (it can carry text
    from the database)."""
    return error.code if isinstance(error, Problem) else type(error).__name__


class RolloutMonitor:
    """`plans` is the consumer's cache (read for the target's required capabilities); `wake` makes
    the consumer pass at once after a transition. `lock_timeout` is how long one evaluation waits for
    the rollout row (a test hook; the spec's value is 5 s)."""

    def __init__(
        self,
        db: Database,
        sessions: SessionRegistry,
        plans: Mapping[UUID, SetPlan],
        wake: Callable[[], None],
        *,
        clock: Callable[[], datetime] = utc_now,
        lock_timeout: str = LOCK_TIMEOUT,
    ) -> None:
        self.db = db
        self.sessions = sessions
        self.plans = plans
        self.wake = wake
        self.clock = clock
        self.lock_timeout = lock_timeout
        self._pending: set[UUID] = set()
        self._held_logged: set[UUID] = set()
        self._event = asyncio.Event()

    def poke(self, set_id: UUID) -> None:
        self._pending.add(set_id)
        self._event.set()

    async def run(self, stop: asyncio.Event) -> None:
        """Evaluates poked sets as they come and every open rollout every `TICK_SECONDS` (read at use
        time), until `stop` is set. Nothing but `stop` (or cancellation) ends it."""
        loop = asyncio.get_running_loop()
        next_tick = loop.time() + TICK_SECONDS
        while not stop.is_set():
            waits = [asyncio.ensure_future(self._event.wait()), asyncio.ensure_future(stop.wait())]
            try:
                await asyncio.wait(waits, timeout=max(0.0, next_tick - loop.time()), return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()
                await asyncio.gather(*waits, return_exceptions=True)
            if stop.is_set():
                return
            if loop.time() >= next_tick:
                next_tick = loop.time() + TICK_SECONDS
                try:
                    async with self.db.connection() as conn, conn.transaction():
                        for set_id, _ in await rollouts_store.open_ids(conn, tuple(plan.EVALUATED_STATES)):
                            self._pending.add(set_id)
                except Exception as error:  # noqa: BLE001 - a database outage: the next tick tries again
                    log("rollout_tick_failed", level="error", reason=_failure(error))
            self._event.clear()
            pending, self._pending = self._pending, set()
            for set_id in sorted(pending):
                try:
                    await self.evaluate_set(set_id)
                except Exception as error:  # noqa: BLE001 - one set must not stop the others; the tick retries
                    log("rollout_evaluation_failed", level="error", set_id=set_id, reason=_failure(error))

    async def evaluate_set(self, set_id: UUID) -> None:
        async with self.db.connection() as conn, conn.transaction():
            ids = [rid for _, rid in await rollouts_store.open_ids(conn, tuple(plan.EVALUATED_STATES), set_id)]
        for rollout_id in ids:
            await self.evaluate(set_id, rollout_id)

    async def evaluate(self, set_id: UUID, rollout_id: UUID) -> None:
        """One rollout, in one transaction. The rollout is read again under its row lock, so a change
        that committed since the caller listed it (a promote, a halt, a supersede) is seen; a row held
        by another transaction past `lock_timeout` is skipped: that change NOTIFYs or the tick
        evaluates again. The log lines and the wake-up come after the commit."""
        changed: tuple[str, str, str] | None = None
        gate: bool | None = None
        try:
            async with self.db.connection() as conn, conn.transaction():
                await conn.execute("SELECT set_config('lock_timeout', %s, true)", (self.lock_timeout,))
                try:
                    rollout = await rollouts_store.lock(conn, set_id, rollout_id)
                except psycopg.errors.LockNotAvailable:
                    raise _RowBusy from None
                if rollout is None or rollout.state not in plan.EVALUATED_STATES:
                    return
                epoch = await epochs_store.get(conn, set_id)
                target = await revisions_store.meta(conn, set_id, rollout.target_generation)
                assert target is not None, "a rollout's target revision exists (foreign key)"
                key = (epoch, target.generation, target.content_sha256)
                members = await self._members(conn, set_id, rollout.cohort, key)
                result = plan.evaluate(rollout.state, rollout.gate_since, rollout.soak_seconds, key, members, self.clock(),
                                       cohort_size=len(rollout.cohort))
                if result.state == "promoted" and rollout.state != "promoted":
                    pins = await secrets_store.pins_of(conn, set_id, rollout.target_generation)
                    revoked = await secrets_store.revoked_among(conn, set_id, pins)
                    if not revoked:
                        self._held_logged.discard(rollout.id)
                    if revoked:
                        if rollout.id not in self._held_logged:
                            if len(self._held_logged) >= 1024:
                                self._held_logged.clear()  # a repeated line at worst; the set never grows without bound
                            self._held_logged.add(rollout.id)
                            for pin in revoked[:20]:
                                log(
                                    "rollout_promotion_held",
                                    level="warn",
                                    set_id=set_id,
                                    rollout_id=rollout.id,
                                    secret_id=pin.secret_id,
                                    secret_version=pin.version,
                                )
                        return
                if result.state != rollout.state:
                    changed = (rollout.state, result.state, await self._transition(conn, rollout, result))
                elif result.gate_since != rollout.gate_since:
                    await rollouts_store.set_gate(conn, rollout.id, result.gate_since)
                    gate = result.gate_since is not None
        except _RowBusy:
            log("rollout_evaluation_skipped", level="warn", set_id=set_id, rollout_id=rollout_id, reason="rollout_locked")
            return
        if changed is not None:
            previous, state, reason = changed
            log("rollout_state", set_id=set_id, rollout_id=rollout_id, reason=reason, **{"from": previous, "to": state})
            self.wake()
        elif gate is not None:
            log("rollout_gate", set_id=set_id, rollout_id=rollout_id, open=gate)

    async def _members(self, conn: Connection, set_id: UUID, cohort: list[str], key: plan.Key) -> list[plan.Member]:
        """The frozen cohort's nodes still registered in the set (§4.4), as `plan.Member`s."""
        cached = self.plans.get(set_id)
        target = cached.target if cached is not None and cached.target.key == key else None
        members = []
        for row in await status_store.cohort(conn, set_id, cohort):
            if not row.registered:
                continue
            session = self.sessions.by_node.get(row.node_id)
            missing: tuple[str, ...] = ()
            if target is not None and session is not None and session.set_id == set_id:
                missing = tuple(missing_for(target, session.hello))
            active: plan.Key | None = None
            if row.active_epoch is not None and row.active_generation is not None and row.active_sha256 is not None:
                active = (row.active_epoch, row.active_generation, bytes(row.active_sha256))
            for_target = (row.last_result_epoch, row.last_result_generation) == key[:2]
            members.append(plan.Member(
                node_id=row.node_id,
                connected=row.connected,
                active=active,
                missing=missing,
                result=row.last_result if for_target else None,
                errors=tuple((e.get("code", ""), e.get("pointer", "")) for e in row.last_errors) if for_target else (),
            ))
        return members

    async def _transition(self, conn: Connection, rollout: rollouts_store.Rollout, result: plan.Evaluation) -> str:
        """Writes the new state (and its audit row for a halt or a promotion) and NOTIFYs; returns the
        log reason. Each write requires the state just read under the row lock."""
        expected = {rollout.state}
        details: dict[str, Any] = {
            "rollout_id": str(rollout.id), "generation": rollout.target_generation, "automatic": True,
            "previous_state": rollout.state, "state": result.state,
        }
        if result.state == "halted":
            await rollouts_store.halt(conn, rollout.set_id, rollout.id, ACTOR, list(result.halt_reason), expected)
            details.update(node_id=result.offender, error_codes=list(result.error_codes[:MAX_ERROR_CODES]))
            await write(conn, AuditEntry(ACTOR, None, "rollout.halt", rollout.set_id, str(uuid.uuid4()), details), "ok")
            if plan.COHORT_LOST in result.error_codes:
                reason = "cohort_lost"
            else:
                reason = "capability_missing" if plan.CAPABILITY_MISSING in result.error_codes else "nack"
        elif result.state == "promoted":
            await rollouts_store.promote(conn, rollout.set_id, rollout.id, ACTOR, expected)
            await write(conn, AuditEntry(ACTOR, None, "rollout.promote", rollout.set_id, str(uuid.uuid4()), details), "ok")
            reason = "soak_elapsed"
        else:
            # `canary` <-> `blocked`: logged, not audited (§7.4).
            await rollouts_store.set_state(conn, rollout.set_id, rollout.id, result.state, expected)
            if result.gate_since is not None:
                await rollouts_store.set_gate(conn, rollout.id, result.gate_since)
            reason = "restart_required" if result.state == "blocked" else "restart_done"
        await conn.execute("SELECT pg_notify(%s, %s)", (outbox_store.CHANNEL, str(rollout.set_id)))
        return reason
