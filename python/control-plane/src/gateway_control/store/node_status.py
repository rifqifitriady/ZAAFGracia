"""`node_status` (C2 spec §7.4, §8): per-node convergence. Written only by the distributor; read by
`GET /api/v1/deployment-sets/{id}/nodes`."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from gateway_control.store.pool import Connection

# `connected` in the API needs a heartbeat seen within this many seconds (spec §9).
CONNECTED_WITHIN_SECONDS = 90

Revision = tuple[int | None, int | None, bytes | None]
"""(epoch, generation, payload sha256) as a node reported it; all None when unset."""


# --- distributor writes --------------------------------------------------------------------------


async def disconnect_all(conn: Connection) -> None:
    """At distributor startup: no stream survives a restart."""
    await conn.execute("UPDATE node_status SET connected = false, disconnected_at = now() WHERE connected")


async def accepted(
    conn: Connection,
    node_id: str,
    set_id: UUID,
    *,
    runtime_version: str,
    capabilities: list[str],
    payload_formats: list[str],
    cert_serial: str,
    cert_not_after: datetime,
    reported: Revision,
) -> datetime | None:
    """Returns the row's new `connected_at`, which identifies this stream to `closed`; None when
    `node_id` is no longer registered to `set_id` (deleted or moved meanwhile, C3 review L1), and
    then nothing is written.

    `active_*` restarts from what the Hello reports as active: a node that restarted runs nothing
    from before until it reports it. `compatibility` restarts at `unknown` (C3 review N-6): it is
    written again on the stream's first offer, against the capabilities of this Hello."""
    cursor = await conn.execute(
        """INSERT INTO node_status (node_id, connected, connected_at, last_seen_at, runtime_version, capabilities,
                                    payload_formats, cert_serial, cert_not_after, reported_epoch, reported_generation,
                                    reported_sha256, active_epoch, active_generation, active_sha256)
           SELECT %s, true, now(), now(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
           WHERE EXISTS (SELECT 1 FROM node_identities WHERE node_id = %s AND set_id = %s)
           ON CONFLICT (node_id) DO UPDATE SET
               connected = true, connected_at = now(), last_seen_at = now(),
               runtime_version = EXCLUDED.runtime_version, capabilities = EXCLUDED.capabilities,
               payload_formats = EXCLUDED.payload_formats, cert_serial = EXCLUDED.cert_serial,
               cert_not_after = EXCLUDED.cert_not_after, reported_epoch = EXCLUDED.reported_epoch,
               reported_generation = EXCLUDED.reported_generation, reported_sha256 = EXCLUDED.reported_sha256,
               active_epoch = EXCLUDED.active_epoch, active_generation = EXCLUDED.active_generation,
               active_sha256 = EXCLUDED.active_sha256, compatibility = 'unknown', missing_capabilities = '{}',
               held_reason = NULL
           RETURNING connected_at""",
        (node_id, runtime_version, capabilities, payload_formats, cert_serial, cert_not_after, *reported, *reported,
         node_id, set_id),
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    connected_at: datetime = row["connected_at"]
    return connected_at


async def sent(conn: Connection, node_id: str, epoch: int, generation: int) -> None:
    await conn.execute(
        """UPDATE node_status SET last_sent_epoch = %s, last_sent_generation = %s, last_sent_at = now(), held_reason = NULL
           WHERE node_id = %s""",
        (epoch, generation, node_id),
    )


async def compatibility(conn: Connection, node_id: str, missing: list[str]) -> None:
    await conn.execute(
        "UPDATE node_status SET compatibility = %s, missing_capabilities = %s WHERE node_id = %s",
        ("incompatible" if missing else "compatible", missing, node_id),
    )


async def held(conn: Connection, node_id: str, reason: str | None) -> None:
    """The distributor did not send the node's desired revision, and why (`secret_revoked`,
    `secret_provider_missing`, `secret_unavailable` or `tls_version`, the values the column allows).
    None clears the hold: the node is offered nothing that is held any more."""
    await conn.execute("UPDATE node_status SET held_reason = %s WHERE node_id = %s", (reason, node_id))


async def result(
    conn: Connection,
    node_id: str,
    *,
    ack: bool,
    epoch: int,
    generation: int,
    errors: list[dict[str, str]],
    active: Revision,
) -> None:
    await conn.execute(
        """UPDATE node_status SET last_result = %s, last_result_epoch = %s, last_result_generation = %s,
               last_result_at = now(), last_errors = %s, active_epoch = %s, active_generation = %s,
               active_sha256 = %s
           WHERE node_id = %s""",
        ("ack" if ack else "nack", epoch, generation, Jsonb(errors), *active, node_id),
    )


async def closed(conn: Connection, node_id: str, connected_at: datetime | None = None) -> None:
    """With `connected_at`, only while the row still belongs to that stream: a newer stream of the
    node that was accepted meanwhile stays connected."""
    await conn.execute(
        """UPDATE node_status SET connected = false, disconnected_at = now()
           WHERE node_id = %s AND (%s::timestamptz IS NULL OR connected_at = %s)""",
        (node_id, connected_at, connected_at),
    )


async def seen(conn: Connection, node_ids: list[str]) -> None:
    """One statement for every open stream that received a message since the last flush."""
    await conn.execute("UPDATE node_status SET last_seen_at = now() WHERE node_id = ANY(%s)", (node_ids,))


# --- API reads -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class NodeRow:
    node_id: str
    description: str | None
    canary: bool
    connected: bool
    connected_at: datetime | None
    disconnected_at: datetime | None
    last_seen_at: datetime | None
    runtime_version: str | None
    capabilities: list[str]
    compatibility: str
    missing_capabilities: list[str]
    cert_serial: str | None
    cert_not_after: datetime | None
    active_epoch: int | None
    active_generation: int | None
    active_sha256: bytes | None
    active_max_stale_seconds: int | None  # the limit stored on the node's active revision (C3 §11)
    last_result: str | None
    last_result_epoch: int | None
    last_result_generation: int | None
    last_result_at: datetime | None
    last_errors: list[dict[str, Any]]
    held_reason: str | None = None


_CONNECTED = f"coalesce(s.connected AND s.last_seen_at >= now() - interval '{CONNECTED_WITHIN_SECONDS} seconds', false)"

_ROWS = f"""
SELECT n.node_id, n.description, n.canary, {_CONNECTED} AS connected,
       s.connected_at, s.disconnected_at, s.last_seen_at, s.runtime_version, coalesce(s.capabilities, '{{}}') AS capabilities,
       coalesce(s.compatibility, 'unknown') AS compatibility,
       coalesce(s.missing_capabilities, '{{}}') AS missing_capabilities, s.cert_serial, s.cert_not_after,
       s.active_epoch, s.active_generation, s.active_sha256, r.max_stale_seconds AS active_max_stale_seconds,
       s.last_result, s.last_result_epoch, s.last_result_generation, s.last_result_at, coalesce(s.last_errors, '[]') AS last_errors, s.held_reason
FROM node_identities n LEFT JOIN node_status s ON s.node_id = n.node_id
LEFT JOIN revisions r ON r.set_id = n.set_id AND r.generation = s.active_generation
"""


async def page(conn: Connection, set_id: UUID, after: str | None, limit: int) -> list[NodeRow]:
    cursor = await conn.execute(
        _ROWS + " WHERE n.set_id = %s AND (%s::text IS NULL OR n.node_id > %s) ORDER BY n.node_id LIMIT %s",
        (set_id, after, after, limit),
    )
    return [NodeRow(**row) for row in await cursor.fetchall()]


Target = tuple[int | None, bytes | None]
"""(generation, content sha256) of a desired revision; (None, None) when there is none."""


async def summary(
    conn: Connection, set_id: UUID, epoch: int, *, target: Target, baseline: Target, everyone: bool, cohort: list[str]
) -> dict[str, Any]:
    """Counts over every registered node of the set: registered, connected, converged (active equals
    the node's own desired revision: `target` for every node when `everyone`, else for the nodes in
    `cohort`, `baseline` for the others), nacked (last result was a NACK), cohort (registered
    members of `cohort`), and `generations[]` by active revision (C3 §11)."""
    cursor = await conn.execute(
        f"""SELECT count(*) AS registered,
                   count(*) FILTER (WHERE {_CONNECTED}) AS connected,
                   count(*) FILTER (WHERE s.active_epoch = %(epoch)s AND (
                       ((%(everyone)s OR n.node_id = ANY(%(cohort)s))
                            AND s.active_generation = %(t_gen)s AND s.active_sha256 = %(t_sha)s)
                       OR (NOT (%(everyone)s OR n.node_id = ANY(%(cohort)s))
                            AND s.active_generation = %(b_gen)s AND s.active_sha256 = %(b_sha)s))) AS converged,
                   count(*) FILTER (WHERE s.last_result = 'nack') AS nacked,
                   count(*) FILTER (WHERE n.node_id = ANY(%(cohort)s)) AS cohort
            FROM node_identities n LEFT JOIN node_status s ON s.node_id = n.node_id
            WHERE n.set_id = %(set_id)s""",
        {"epoch": epoch, "everyone": everyone, "cohort": cohort, "t_gen": target[0], "t_sha": target[1],
         "b_gen": baseline[0], "b_sha": baseline[1], "set_id": set_id},
    )
    row = await cursor.fetchone()
    assert row is not None
    counts: dict[str, Any] = {key: int(row[key]) for key in ("registered", "connected", "converged", "nacked", "cohort")}
    cursor = await conn.execute(
        """SELECT s.active_epoch AS epoch, s.active_generation AS generation, count(*) AS nodes
           FROM node_identities n LEFT JOIN node_status s ON s.node_id = n.node_id
           WHERE n.set_id = %s
           GROUP BY s.active_epoch, s.active_generation
           ORDER BY s.active_generation DESC NULLS LAST, s.active_epoch DESC NULLS LAST""",
        (set_id,),
    )
    counts["generations"] = [
        {"epoch": r["epoch"], "generation": r["generation"], "nodes": int(r["nodes"])} for r in await cursor.fetchall()
    ]
    return counts


# --- C3: rollout detail (spec §7.3) --------------------------------------------------------------


@dataclass(frozen=True)
class CohortRow:
    """A frozen cohort node, registered in the set or not (a deleted registration drops its status)."""

    node_id: str
    registered: bool
    connected: bool
    active_epoch: int | None
    active_generation: int | None
    active_sha256: bytes | None
    last_result: str | None
    last_result_epoch: int | None
    last_result_generation: int | None
    last_result_at: datetime | None
    last_errors: list[dict[str, Any]]


async def cohort(conn: Connection, set_id: UUID, node_ids: list[str]) -> list[CohortRow]:
    cursor = await conn.execute(
        f"""SELECT c.node_id, n.node_id IS NOT NULL AS registered, {_CONNECTED} AS connected,
                   s.active_epoch, s.active_generation, s.active_sha256, s.last_result, s.last_result_epoch,
                   s.last_result_generation, s.last_result_at, coalesce(s.last_errors, '[]') AS last_errors
            FROM unnest(%s::text[]) AS c(node_id)
            LEFT JOIN node_identities n ON n.node_id = c.node_id AND n.set_id = %s
            LEFT JOIN node_status s ON s.node_id = n.node_id
            ORDER BY c.node_id""",
        (node_ids, set_id),
    )
    return [CohortRow(**row) for row in await cursor.fetchall()]


async def rollout_counts(conn: Connection, set_id: UUID, target: Revision, baseline: Revision) -> dict[str, int]:
    """Over the set's registered nodes, by active revision: on the target, on the baseline (both at
    the current epoch), on another revision, or on none."""
    cursor = await conn.execute(
        """SELECT count(*) AS registered,
                  count(*) FILTER (WHERE s.active_generation IS NULL) AS none,
                  count(*) FILTER (WHERE s.active_epoch = %s AND s.active_generation = %s AND s.active_sha256 = %s) AS on_target,
                  count(*) FILTER (WHERE s.active_epoch = %s AND s.active_generation = %s AND s.active_sha256 = %s) AS on_baseline
           FROM node_identities n LEFT JOIN node_status s ON s.node_id = n.node_id
           WHERE n.set_id = %s""",
        (*target, *baseline, set_id),
    )
    row = await cursor.fetchone()
    assert row is not None
    on_target, on_baseline, none = int(row["on_target"]), int(row["on_baseline"]), int(row["none"])
    return {"on_target": on_target, "on_baseline": on_baseline, "other": int(row["registered"]) - on_target - on_baseline - none, "none": none}
