"""A set's rollout plan, built from `rollouts`, `revisions` and `set_epochs` (C3 spec §9; replaces
C2's `snapshots.py`). `SetSnapshot` and `SecretOpenError` live in `gateway_distributor.snapshot`; they
are imported here because the plan is built from them.

A `SetPlan` holds the set's epoch, its newest rollout (id, version, state, cohort) and that rollout's
target and baseline snapshots, each read from `revisions` and digest-checked as in C2: at most two
documents per set. `SetPlan.desired(node_id)` is the snapshot that node should run (`plan.py`
§4.5). The plan key `(epoch, rollout id, rollout version, target generation, target sha256)` changes
on a publish, a rollback, a fence, a restore and every rollout state change, never on a gate update.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from gateway_control import plan
from gateway_control.credential_refs import declared_key_sets
from gateway_control.distributor.capabilities import required_capabilities
from gateway_control.store.pool import Connection

from gateway_distributor.snapshot import SecretOpenError, SetSnapshot

__all__ = ["DigestMismatch", "RevisionMissing", "SecretOpenError", "SetPlan", "SetSnapshot", "load_plan", "plan_keys"]

PlanKey = tuple[int, UUID, int, int, bytes]


class DigestMismatch(Exception):
    """A target or baseline document that does not hash to its `content_sha256`; callers send nothing
    for the set and log `event`."""

    event = "revision_digest_mismatch"

    def __init__(self, set_id: UUID, generation: int) -> None:
        super().__init__(f"revision {generation} of {set_id} does not match its content_sha256")
        self.set_id = set_id
        self.generation = generation


class RevisionMissing(DigestMismatch):
    """The rollout's target or baseline revision is gone: a restore committed between `load_plan`'s
    two reads. Recoverable exactly like a digest mismatch: nothing is sent now, the next pass or
    Hello reads the restored history."""

    event = "revision_missing"

    def __init__(self, set_id: UUID, generation: int) -> None:
        Exception.__init__(self, f"revision {generation} of {set_id} is gone")
        self.set_id = set_id
        self.generation = generation


@dataclass(frozen=True)
class SetPlan:
    set_id: UUID
    epoch: int
    rollout_id: UUID
    rollout_version: int
    state: str
    cohort: frozenset[str]
    target: SetSnapshot
    baseline: SetSnapshot | None

    @property
    def key(self) -> PlanKey:
        return (self.epoch, self.rollout_id, self.rollout_version, self.target.generation, self.target.sha256)

    def view(self) -> plan.RolloutView:
        baseline = self.baseline.generation if self.baseline is not None else None
        return plan.RolloutView(self.state, self.target.generation, baseline, self.cohort)

    def with_pins(self, target: SetSnapshot, baseline: SetSnapshot | None) -> SetPlan:
        return replace(self, target=target, baseline=baseline)

    def desired(self, node_id: str) -> SetSnapshot | None:
        generation = plan.desired_generation(self.view(), node_id)
        if generation == self.target.generation:
            return self.target
        if self.baseline is not None and generation == self.baseline.generation:
            return self.baseline
        return None


def _snapshot(set_id: UUID, epoch: int, row: dict[str, Any]) -> SetSnapshot:
    document = bytes(row["document"])
    sha = bytes(row["content_sha256"])
    if hashlib.sha256(document).digest() != sha:
        raise DigestMismatch(set_id, int(row["generation"]))
    try:
        parsed = json.loads(document)
    except (ValueError, RecursionError):
        # C1 stores canonical JSON; bytes that are not are still sent as published, and the node's
        # own checks NACK them. Raising here would stop every pass at this set.
        parsed = None
    return SetSnapshot(
        set_id=set_id,
        epoch=epoch,
        generation=int(row["generation"]),
        sha256=sha,
        document=document,
        required=tuple(required_capabilities(parsed, max_stale_seconds=row["max_stale_seconds"])),
        max_stale_seconds=row["max_stale_seconds"],
        # The key sets `spec.credential_sets` declares: a node needs each before it is sent this snapshot.
        needs=tuple(sorted({key_set for key_set, _, _ in declared_key_sets(parsed)})) if parsed is not None else (),
    )


async def load_plan(conn: Connection, set_id: UUID) -> SetPlan | None:
    """The plan of the set's newest rollout; None before the first publish (or when a restore left
    no rollout). Raises DigestMismatch when the target or the baseline document does not hash to its
    `content_sha256`, and RevisionMissing (a DigestMismatch) when a restore removed one of them
    between the two reads."""
    cursor = await conn.execute(
        """SELECT e.epoch, r.id, r.version, r.state, r.cohort, r.target_generation, r.baseline_generation
           FROM set_epochs e
           JOIN LATERAL (SELECT id, version, state, cohort, target_generation, baseline_generation FROM rollouts
                         WHERE set_id = e.set_id ORDER BY target_generation DESC LIMIT 1) r ON true
           WHERE e.set_id = %s""",
        (set_id,),
    )
    head = await cursor.fetchone()
    if head is None:
        return None
    # A promoted rollout's desired revision is its target for every node, so its baseline is neither
    # read nor hashed (a damaged old baseline must not block a healthy target; one document per set).
    baseline_generation = head["baseline_generation"] if head["state"] != "promoted" else None
    generations = [head["target_generation"]]
    if baseline_generation is not None:
        generations.append(baseline_generation)
    cursor = await conn.execute(
        """SELECT generation, content_sha256, document, max_stale_seconds FROM revisions
           WHERE set_id = %s AND generation = ANY(%s)""",
        (set_id, generations),
    )
    revisions = {int(row["generation"]): row for row in await cursor.fetchall()}
    epoch = int(head["epoch"])
    for generation in generations:
        if generation not in revisions:
            raise RevisionMissing(set_id, int(generation))
    target = _snapshot(set_id, epoch, revisions[head["target_generation"]])
    baseline = None
    if baseline_generation is not None:
        baseline = _snapshot(set_id, epoch, revisions[baseline_generation])
    return SetPlan(
        set_id=set_id,
        epoch=epoch,
        rollout_id=head["id"],
        rollout_version=int(head["version"]),
        state=head["state"],
        cohort=frozenset(head["cohort"]),
        target=target,
        baseline=baseline,
    )


async def plan_keys(conn: Connection, set_ids: list[UUID]) -> dict[UUID, PlanKey]:
    """The plan key of each set, read without the documents. A set with no rollout (never
    published, or a restore removed them all) is absent."""
    cursor = await conn.execute(
        """SELECT e.set_id, e.epoch, r.id, r.version, r.target_generation, v.content_sha256
           FROM set_epochs e
           JOIN LATERAL (SELECT id, version, target_generation FROM rollouts
                         WHERE set_id = e.set_id ORDER BY target_generation DESC LIMIT 1) r ON true
           JOIN revisions v ON v.set_id = e.set_id AND v.generation = r.target_generation
           WHERE e.set_id = ANY(%s)""",
        (set_ids,),
    )
    return {
        row["set_id"]: (int(row["epoch"]), row["id"], int(row["version"]), int(row["target_generation"]), bytes(row["content_sha256"]))
        for row in await cursor.fetchall()
    }
