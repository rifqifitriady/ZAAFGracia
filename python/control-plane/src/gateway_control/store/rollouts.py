"""`rollouts` (C3 spec §4, §6): one per revision, created in the publish or rollback transaction.

At most one rollout per set is open (`canary`, `blocked`, `halted`); the 0003 trigger enforces the
legal transitions and moves `version` (the ETag) by one on every state change. Lock order: publish
and rollback lock the set row, then the open rollout row (`create`); promote, halt and the
distributor lock only the rollout row (`lock`).
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from gateway_control import plan
from gateway_control.store.pool import Connection


@dataclass(frozen=True)
class Rollout:
    id: UUID
    set_id: UUID
    target_generation: int
    baseline_generation: int | None
    mode: str
    state: str
    cohort: list[str]
    soak_seconds: int
    gate_since: datetime | None
    version: int
    halt_reason: list[dict[str, Any]] | None
    created_by: str
    created_at: datetime
    promoted_by: str | None
    promoted_at: datetime | None
    halted_by: str | None
    ended_at: datetime | None

    def view(self) -> plan.RolloutView:
        return plan.RolloutView(self.state, self.target_generation, self.baseline_generation, frozenset(self.cohort))


_COLUMNS = """id, set_id, target_generation, baseline_generation, mode, state, cohort, soak_seconds, gate_since, version,
              halt_reason, created_by, created_at, promoted_by, promoted_at, halted_by, ended_at"""
_OPEN = "('canary', 'blocked', 'halted')"


async def get(conn: Connection, set_id: UUID, rollout_id: UUID) -> Rollout | None:
    cursor = await conn.execute(f"SELECT {_COLUMNS} FROM rollouts WHERE id = %s AND set_id = %s", (rollout_id, set_id))
    row = await cursor.fetchone()
    return Rollout(**row) if row else None


async def lock(conn: Connection, set_id: UUID, rollout_id: UUID) -> Rollout | None:
    """The rollout row, locked for the rest of the transaction (promote, halt, the distributor)."""
    cursor = await conn.execute(
        f"SELECT {_COLUMNS} FROM rollouts WHERE id = %s AND set_id = %s FOR UPDATE", (rollout_id, set_id)
    )
    row = await cursor.fetchone()
    return Rollout(**row) if row else None


async def newest(conn: Connection, set_id: UUID) -> Rollout | None:
    """The rollout of the set's newest revision: what decides each node's desired revision."""
    cursor = await conn.execute(
        f"SELECT {_COLUMNS} FROM rollouts WHERE set_id = %s ORDER BY target_generation DESC LIMIT 1", (set_id,)
    )
    row = await cursor.fetchone()
    return Rollout(**row) if row else None


async def page(conn: Connection, set_id: UUID, before: int | None, limit: int) -> list[Rollout]:
    """Newest first by target generation."""
    cursor = await conn.execute(
        f"""SELECT {_COLUMNS} FROM rollouts WHERE set_id = %s AND (%s::bigint IS NULL OR target_generation < %s)
            ORDER BY target_generation DESC LIMIT %s""",
        (set_id, before, before, limit),
    )
    return [Rollout(**row) for row in await cursor.fetchall()]


async def open_ids(conn: Connection, states: tuple[str, ...], set_id: UUID | None = None) -> list[tuple[UUID, UUID]]:
    """(set id, rollout id) of every rollout in one of `states`, of one set when `set_id` is given."""
    cursor = await conn.execute(
        "SELECT set_id, id FROM rollouts WHERE state = ANY(%s) AND (%s::uuid IS NULL OR set_id = %s) ORDER BY set_id",
        (list(states), set_id, set_id),
    )
    return [(row["set_id"], row["id"]) for row in await cursor.fetchall()]


async def create(
    conn: Connection, set_id: UUID, target_generation: int, *, requested_mode: str, actor: str, soak_seconds: int
) -> tuple[Rollout, UUID | None]:
    """§4.2, inside the publish or rollback transaction after the set lock. Returns the new rollout
    and the id of the open rollout it superseded (None when there was none)."""
    cursor = await conn.execute(f"SELECT {_COLUMNS} FROM rollouts WHERE set_id = %s AND state IN {_OPEN} FOR UPDATE", (set_id,))
    row = await cursor.fetchone()
    open_rollout = Rollout(**row) if row else None
    cursor = await conn.execute(
        "SELECT max(target_generation) AS baseline FROM rollouts WHERE set_id = %s AND state = 'promoted'", (set_id,)
    )
    baseline_row = await cursor.fetchone()
    baseline = baseline_row["baseline"] if baseline_row else None
    cursor = await conn.execute("SELECT node_id, canary FROM node_identities WHERE set_id = %s", (set_id,))
    nodes = await cursor.fetchall()
    created = plan.create(
        requested_mode,
        [n["node_id"] for n in nodes if n["canary"]],
        open_rollout.cohort if open_rollout is not None else (),
        [n["node_id"] for n in nodes],
    )
    if open_rollout is not None:
        await conn.execute(
            "UPDATE rollouts SET state = 'superseded', ended_at = now(), version = version + 1 WHERE id = %s",
            (open_rollout.id,),
        )
    promoted = created.state == "promoted"
    cursor = await conn.execute(
        f"""INSERT INTO rollouts (set_id, target_generation, baseline_generation, mode, state, cohort, soak_seconds, created_by,
                                  promoted_by, promoted_at, ended_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN now() END, CASE WHEN %s THEN now() END)
            RETURNING {_COLUMNS}""",
        (set_id, target_generation, baseline, created.mode, created.state, list(created.cohort), soak_seconds, actor,
         actor if promoted else None, promoted, promoted),
    )
    inserted = await cursor.fetchone()
    assert inserted is not None
    return Rollout(**inserted), open_rollout.id if open_rollout is not None else None


class RolloutNotUpdated(RuntimeError):
    """A guarded update matched no row: the caller broke the lock protocol (it must hold the rollout row
    lock and have checked the state first). Never an expected outcome, so it surfaces as a server error
    and rolls the transaction back instead of silently skipping or double-applying a transition."""


def _states(expected: Collection[str]) -> list[str]:
    return sorted(expected)


async def promote(conn: Connection, set_id: UUID, rollout_id: UUID, actor: str, expected: Collection[str]) -> Rollout:
    """`expected` (the states the caller just checked under the row lock) -> `promoted`."""
    cursor = await conn.execute(
        f"""UPDATE rollouts SET state = 'promoted', version = version + 1, promoted_by = %s, promoted_at = now(), ended_at = now()
            WHERE id = %s AND set_id = %s AND state = ANY(%s) RETURNING {_COLUMNS}""",
        (actor, rollout_id, set_id, _states(expected)),
    )
    row = await cursor.fetchone()
    if row is None:
        raise RolloutNotUpdated(f"promote: rollout {rollout_id} of set {set_id} is not in {_states(expected)}")
    return Rollout(**row)


async def halt(
    conn: Connection, set_id: UUID, rollout_id: UUID, actor: str, reasons: list[dict[str, Any]], expected: Collection[str]
) -> Rollout:
    """`expected` -> `halted`, with the reasons (capped) and the gate closed."""
    cursor = await conn.execute(
        f"""UPDATE rollouts SET state = 'halted', version = version + 1, halted_by = %s, halt_reason = %s, gate_since = NULL
            WHERE id = %s AND set_id = %s AND state = ANY(%s) RETURNING {_COLUMNS}""",
        (actor, Jsonb(reasons[: plan.MAX_HALT_REASONS]), rollout_id, set_id, _states(expected)),
    )
    row = await cursor.fetchone()
    if row is None:
        raise RolloutNotUpdated(f"halt: rollout {rollout_id} of set {set_id} is not in {_states(expected)}")
    return Rollout(**row)


async def set_state(conn: Connection, set_id: UUID, rollout_id: UUID, state: str, expected: Collection[str]) -> None:
    """`canary` <-> `blocked`; the gate restarts from closed."""
    cursor = await conn.execute(
        """UPDATE rollouts SET state = %s, version = version + 1, gate_since = NULL
           WHERE id = %s AND set_id = %s AND state = ANY(%s)""",
        (state, rollout_id, set_id, _states(expected)),
    )
    if cursor.rowcount != 1:
        raise RolloutNotUpdated(f"set_state: rollout {rollout_id} of set {set_id} is not in {_states(expected)}")


async def set_gate(conn: Connection, rollout_id: UUID, gate_since: datetime | None) -> None:
    """The gate opened (a time) or closed (None); the version does not move."""
    await conn.execute("UPDATE rollouts SET gate_since = %s WHERE id = %s", (gate_since, rollout_id))


async def reset_gates(conn: Connection) -> None:
    """At distributor startup: every node is marked disconnected, so every soak restarts (§4.4)."""
    await conn.execute("UPDATE rollouts SET gate_since = NULL WHERE state IN ('canary', 'blocked') AND gate_since IS NOT NULL")
