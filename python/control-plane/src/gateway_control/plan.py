"""Rollout planning (C3 spec §4): pure functions shared by the Admin API and the distributor.

No I/O. Callers read the rows, call these functions and write what they return:
- `create`: cohort, mode and state of a new rollout (§4.2);
- `desired_generation`: the revision a node should run (§4.5);
- `classify`: what a NACK means for a rollout (§4.3);
- `evaluate`: the gate, the soak and the automatic transitions (§4.3, §4.4);
- `can_transition`: the legal state changes, which migration 0003's trigger enforces as well.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from gateway_distributor.codes import TEMPORARY_NACK_CODES

STATES = ("canary", "blocked", "halted", "promoted", "superseded")
OPEN_STATES = frozenset({"canary", "blocked", "halted"})
# The states the distributor evaluates; `halted` waits for a person (§4.3).
EVALUATED_STATES = frozenset({"canary", "blocked"})
PROMOTABLE_STATES = frozenset({"canary", "blocked", "halted"})
HALTABLE_STATES = frozenset({"canary", "blocked"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "canary": frozenset({"blocked", "halted", "promoted", "superseded"}),
    "blocked": frozenset({"canary", "halted", "promoted", "superseded"}),
    "halted": frozenset({"promoted", "superseded"}),
    "promoted": frozenset(),
    "superseded": frozenset(),
}
# C2 owner decision D3: the distributor resends a snapshot NACKed only with these codes.
TEMPORARY_CODES = TEMPORARY_NACK_CODES  # one definition, owned by the distributor core
RESTART_REQUIRED = "RESTART_REQUIRED"
CAPABILITY_MISSING = "CAPABILITY_MISSING"
MANUAL_HALT = "MANUAL_HALT"
# Halt reason of a rollout whose cohort was not empty at creation and has no registered member left:
# no canary can ever vouch for the target, so a person decides (spec §4.3, §4.4).
COHORT_LOST = "COHORT_LOST"
MAX_HALT_REASONS = 200

Key = tuple[int, int, bytes]
"""(epoch, generation, content sha256) of a revision as a node runs it."""
NackClass = Literal["temporary", "blocking", "permanent"]


def can_transition(current: str, new: str) -> bool:
    return new in TRANSITIONS.get(current, frozenset())


@dataclass(frozen=True)
class Creation:
    mode: str
    state: str
    cohort: tuple[str, ...]


def create(requested_mode: str, canary_nodes: Iterable[str], open_cohort: Iterable[str], registered: Iterable[str]) -> Creation:
    """§4.2 steps 3-4. A `canary` request takes the set's canary nodes plus the cohort of the open
    rollout it supersedes, limited to the nodes registered in the set now; `immediate` (and every
    rollback) takes none. An empty cohort rolls out at once: mode `immediate`, state `promoted`."""
    cohort: tuple[str, ...] = ()
    if requested_mode == "canary":
        cohort = tuple(sorted((set(canary_nodes) | set(open_cohort)) & set(registered)))
    if cohort:
        return Creation("canary", "canary", cohort)
    return Creation("immediate", "promoted", ())


@dataclass(frozen=True)
class RolloutView:
    """The fields of a set's newest rollout that decide what each node runs."""

    state: str
    target_generation: int
    baseline_generation: int | None
    cohort: frozenset[str]


def desired_generation(rollout: RolloutView | None, node_id: str) -> int | None:
    """§4.5: none before the first publish; the target once promoted or for a cohort node of an open
    rollout; otherwise the baseline (none on a first publish with canaries)."""
    if rollout is None:
        return None
    if rollout.state == "promoted" or node_id in rollout.cohort:
        return rollout.target_generation
    return rollout.baseline_generation


def classify(codes: Sequence[str]) -> NackClass:
    """`temporary`: every code is temporary (C2's D3 retry runs, nothing changes). `blocking`: the
    codes are temporary or `RESTART_REQUIRED`, and `RESTART_REQUIRED` is one of them. Anything else,
    a NACK without codes included, is `permanent`."""
    present = set(codes)
    if present and present <= TEMPORARY_CODES:
        return "temporary"
    if RESTART_REQUIRED in present and present <= TEMPORARY_CODES | {RESTART_REQUIRED}:
        return "blocking"
    return "permanent"


def missing_capabilities(
    required: Iterable[str], capabilities: Iterable[str], payload_formats: Iterable[str], payload_format: str
) -> list[str]:
    """What a node lacks for a snapshot: `payload_format` when it does not accept the native format,
    then each required capability it does not list. Empty means compatible."""
    offered = set(capabilities)
    missing = [] if payload_format in set(payload_formats) else ["payload_format"]
    return missing + [name for name in required if name not in offered]


@dataclass(frozen=True)
class Member:
    """A cohort node registered in the set, as the distributor sees it now.

    `missing`: what it lacks for the target, from its current stream's Hello (empty when it is not
    connected). `result` and `errors`: its last result when it was for the target at the current
    epoch, else None and ()."""

    node_id: str
    connected: bool
    active: Key | None
    missing: tuple[str, ...] = ()
    result: str | None = None
    errors: tuple[tuple[str, str], ...] = ()  # (code, pointer) of that NACK


@dataclass(frozen=True)
class Evaluation:
    state: str
    gate_since: datetime | None
    # Set when `state` became `halted` here: what goes to `rollouts.halt_reason`, and for the audit
    # row the first offending node (in id order) with its codes.
    halt_reason: tuple[dict[str, Any], ...] = ()
    offender: str | None = None
    error_codes: tuple[str, ...] = ()


def evaluate(
    state: str, gate_since: datetime | None, soak_seconds: int, target: Key, members: Sequence[Member], now: datetime,
    *, cohort_size: int,
) -> Evaluation:
    """§4.3 and §4.4 for a rollout in `canary` or `blocked`; any other state is returned unchanged.

    1. A cohort node that is incompatible with the target, or whose result for it is a permanent
       NACK, halts the rollout. `Member.missing` is honoured as given: the caller passes an empty
       `missing` for a node that is not connected (spec §2.3(4), plan decision 5; the consumer is
       the Task 10 monitor), because only a node with a live stream has a Hello to be incompatible by.
    2. Otherwise a `blocking` NACK puts it in `blocked`; without one, `blocked` returns to `canary`.
    3. A `blocked` rollout whose blockers are gone returns to `canary` with the gate as it stands now;
       it is never promoted in the same step. In `canary` the gate holds when every member is connected and runs the target; `gate_since`
       is when it last became true (kept while it holds, None while it does not). With no member the
       gate holds trivially only when the rollout never had a cohort (`cohort_size` 0). The rollout is
       promoted once the gate has held for `soak_seconds`.
    4. `cohort_size` is the size of the frozen cohort at creation. When it is above 0 and no member is
       registered any more (every cohort node was deleted or replaced), nothing can vouch for the
       target: the rollout is halted with `COHORT_LOST` instead of being promoted after the soak. A
       person can still force-promote it or publish again."""
    if state not in EVALUATED_STATES:
        return Evaluation(state, gate_since)
    ordered = sorted(members, key=lambda m: m.node_id)
    reasons: list[dict[str, Any]] = []
    offender: str | None = None
    offender_codes: tuple[str, ...] = ()
    for member in ordered:
        if member.missing:
            found = [{"node_id": member.node_id, "code": CAPABILITY_MISSING, "pointer": ""}]
        elif member.result == "nack" and classify([code for code, _ in member.errors]) == "permanent":
            found = [{"node_id": member.node_id, "code": code, "pointer": pointer} for code, pointer in member.errors]
            found = found or [{"node_id": member.node_id, "code": "", "pointer": ""}]
        else:
            continue
        if offender is None:
            offender, offender_codes = member.node_id, tuple(dict.fromkeys(r["code"] for r in found))
        reasons.extend(found)
    if reasons:
        return Evaluation("halted", None, tuple(reasons[:MAX_HALT_REASONS]), offender, offender_codes)
    if cohort_size > 0 and not ordered:
        return Evaluation("halted", None, ({"node_id": None, "code": COHORT_LOST, "pointer": ""},), None, (COHORT_LOST,))
    if any(m.result == "nack" and classify([code for code, _ in m.errors]) == "blocking" for m in ordered):
        return Evaluation("blocked", None)
    if not all(m.connected and m.active == target for m in ordered):
        return Evaluation("canary", None)
    since = gate_since if gate_since is not None else now
    if state == "blocked":
        # Back to `canary` first (§4.3: only `canary` is promoted automatically); the soak, even a zero
        # one, is compared at the next evaluation.
        return Evaluation("canary", since)
    if (now - since).total_seconds() >= soak_seconds:
        return Evaluation("promoted", since)
    return Evaluation("canary", since)
