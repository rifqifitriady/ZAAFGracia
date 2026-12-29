"""Rollout planning (C3 spec §4): the pure functions of `gateway_control.plan`, table by table."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from gateway_control import plan
from gateway_control.plan import Member, RolloutView

T0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
TARGET = (1, 3, b"t" * 32)
BASELINE = (1, 2, b"b" * 32)


# --- transitions ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("current", "allowed"),
    [
        ("canary", {"blocked", "halted", "promoted", "superseded"}),
        ("blocked", {"canary", "halted", "promoted", "superseded"}),
        ("halted", {"promoted", "superseded"}),
        ("promoted", set()),
        ("superseded", set()),
    ],
)
def test_every_legal_and_illegal_transition(current: str, allowed: set[str]) -> None:
    for new in plan.STATES:
        assert plan.can_transition(current, new) is (new in allowed), (current, new)
    assert plan.PROMOTABLE_STATES == plan.OPEN_STATES and plan.HALTABLE_STATES == {"canary", "blocked"}


# --- creation and cohort (§4.2) ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "canaries", "open_cohort", "registered", "expected"),
    [
        ("canary", ["c1"], [], ["c1", "d1"], ("canary", "canary", ("c1",))),
        # Inheritance: a node unflagged during an open rollout stays in the next cohort.
        ("canary", ["c2"], ["c1"], ["c1", "c2", "d1"], ("canary", "canary", ("c1", "c2"))),
        ("canary", [], ["c1"], ["c1", "d1"], ("canary", "canary", ("c1",))),
        # Only nodes registered in the set now: a deleted cohort node leaves.
        ("canary", ["c1"], ["gone"], ["c1"], ("canary", "canary", ("c1",))),
        ("canary", [], ["gone"], ["d1"], ("immediate", "promoted", ())),
        # A set with no canary node rolls out at once.
        ("canary", [], [], ["d1", "d2"], ("immediate", "promoted", ())),
        ("immediate", ["c1"], ["c2"], ["c1", "c2"], ("immediate", "promoted", ())),
    ],
)
def test_the_cohort_and_the_effective_mode(
    mode: str, canaries: list[str], open_cohort: list[str], registered: list[str], expected: tuple[str, str, tuple[str, ...]]
) -> None:
    created = plan.create(mode, canaries, open_cohort, registered)
    assert (created.mode, created.state, created.cohort) == expected


# --- desired revision per node (§4.5) ------------------------------------------------------------


@pytest.mark.parametrize(
    ("rollout", "node_id", "expected"),
    [
        (None, "d1", None),
        (RolloutView("promoted", 3, 2, frozenset()), "d1", 3),
        (RolloutView("promoted", 3, None, frozenset({"c1"})), "c1", 3),
        (RolloutView("canary", 3, 2, frozenset({"c1"})), "c1", 3),
        (RolloutView("canary", 3, 2, frozenset({"c1"})), "d1", 2),
        (RolloutView("blocked", 3, 2, frozenset({"c1"})), "d1", 2),
        (RolloutView("halted", 3, 2, frozenset({"c1"})), "c1", 3),
        # A first publish with canaries: the other nodes have nothing until the promotion.
        (RolloutView("canary", 1, None, frozenset({"c1"})), "d1", None),
    ],
)
def test_the_desired_generation_of_each_node(rollout: RolloutView | None, node_id: str, expected: int | None) -> None:
    assert plan.desired_generation(rollout, node_id) == expected


# --- NACK classification (§4.3) ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        (["RELOAD_BUSY"], "temporary"),
        (["PREPARE_TIMEOUT", "NOT_READY"], "temporary"),
        (["RESTART_REQUIRED"], "blocking"),
        (["RESTART_REQUIRED", "RELOAD_BUSY"], "blocking"),
        (["RESTART_REQUIRED", "TLS_UNAVAILABLE"], "permanent"),
        (["GENERATION_STALE"], "permanent"),
        (["INTERNAL"], "permanent"),
        # A plugin socket outside the roots, a missing plugin server and a missing plugin (C4d) will not
        # change with a retry: none is temporary, so a rollout halts instead of waiting.
        (["PATH_NOT_ALLOWED"], "permanent"),
        (["PLUGIN_UNAVAILABLE"], "permanent"),
        (["PLUGIN_INVALID"], "permanent"),
        (["PLUGIN_UNAVAILABLE", "RELOAD_BUSY"], "permanent"),
        (["PLUGIN_INVALID", "RESTART_REQUIRED"], "permanent"),
        ([], "permanent"),
    ],
)
def test_nack_classification(codes: list[str], expected: str) -> None:
    assert plan.classify(codes) == expected


def test_the_plugin_confinement_and_handshake_codes_are_not_temporary_codes() -> None:
    for code in ("PATH_NOT_ALLOWED", "PLUGIN_UNAVAILABLE", "PLUGIN_INVALID"):
        assert code not in plan.TEMPORARY_CODES


def test_missing_capabilities() -> None:
    fmt = "gateway.example.org/v1alpha1+json"
    assert plan.missing_capabilities(["routing", "managed"], ["routing", "managed", "jwt"], [fmt], fmt) == []
    assert plan.missing_capabilities(["routing", "managed_staleness"], ["routing"], [], fmt) == ["payload_format", "managed_staleness"]


# --- the gate, the soak and the automatic transitions (§4.3, §4.4) -------------------------------


def member(node_id: str = "c1", **fields: object) -> Member:
    values: dict[str, object] = {"connected": True, "active": TARGET}
    values.update(fields)
    return Member(node_id, **values)  # type: ignore[arg-type]


def evaluate(
    state: str, gate_since: datetime | None, soak: int, target: plan.Key, members: list[Member], now: datetime, *, cohort_size: int | None = None
) -> plan.Evaluation:
    """`plan.evaluate` with the frozen cohort defaulting to the members given (none lost)."""
    return plan.evaluate(state, gate_since, soak, target, members, now, cohort_size=len(members) if cohort_size is None else cohort_size)


def test_the_gate_opens_and_the_soak_promotes_at_300_seconds_not_299() -> None:
    opened = evaluate("canary", None, 300, TARGET, [member()], T0)
    assert (opened.state, opened.gate_since) == ("canary", T0)
    at_299 = evaluate("canary", T0, 300, TARGET, [member()], T0 + timedelta(seconds=299))
    assert (at_299.state, at_299.gate_since) == ("canary", T0)
    at_300 = evaluate("canary", T0, 300, TARGET, [member()], T0 + timedelta(seconds=300))
    assert (at_300.state, at_300.gate_since) == ("promoted", T0)


def test_a_soak_of_zero_promotes_at_the_first_evaluation_and_a_rollout_without_a_cohort_holds_trivially() -> None:
    assert evaluate("canary", None, 0, TARGET, [member()], T0).state == "promoted"
    # The cohort was empty at creation (not a state a rollout is in: such a rollout is created promoted).
    empty = evaluate("canary", None, 300, TARGET, [], T0, cohort_size=0)
    assert (empty.state, empty.gate_since) == ("canary", T0)
    assert evaluate("canary", T0, 300, TARGET, [], T0 + timedelta(seconds=300), cohort_size=0).state == "promoted"


@pytest.mark.parametrize("state", ["canary", "blocked"])
@pytest.mark.parametrize("gate_since", [None, T0])
def test_a_cohort_with_no_registered_member_left_halts_instead_of_promoting(state: str, gate_since: datetime | None) -> None:
    """I3: the cohort was not empty at creation and every node in it was deleted or replaced. Nothing
    ran the target, so even a soak that has long elapsed halts (a clock-free decision: `now` is far past)."""
    lost = evaluate(state, gate_since, 300, TARGET, [], T0 + timedelta(days=1), cohort_size=2)
    assert (lost.state, lost.gate_since) == ("halted", None)
    assert lost.halt_reason == ({"node_id": None, "code": "COHORT_LOST", "pointer": ""},)
    assert (lost.offender, lost.error_codes) == (None, ("COHORT_LOST",))
    assert plan.COHORT_LOST == "COHORT_LOST"
    # One member left (the other was deleted): the gate is that member's alone.
    survivor = evaluate(state, gate_since, 300, TARGET, [member()], T0 + timedelta(days=1), cohort_size=2)
    assert survivor.state != "halted"


def test_the_two_sets_of_temporary_codes_are_one() -> None:
    """`plan.classify` (do not halt) and the distributor's resend decision must agree (m1)."""
    from gateway_distributor import sessions

    assert sessions.TEMPORARY_NACK_CODES == plan.TEMPORARY_CODES == {"RELOAD_BUSY", "PREPARE_TIMEOUT", "NOT_READY", "CREDENTIALS_PENDING"}


@pytest.mark.parametrize(
    "fields",
    [
        {"connected": False},  # disconnected
        {"active": None},  # nothing active yet
        {"active": BASELINE},  # still on the baseline
        {"active": (2, 3, b"t" * 32)},  # a fence's new epoch: the target at another epoch
        {"result": "nack", "errors": (("RELOAD_BUSY", ""),), "active": BASELINE},  # a NACKed node still on the baseline
    ],
)
def test_the_gate_closes_and_the_soak_restarts(fields: dict[str, object]) -> None:
    closed = evaluate("canary", T0, 300, TARGET, [member(), member("c2", **fields)], T0 + timedelta(seconds=400))
    assert (closed.state, closed.gate_since) == ("canary", None)
    reopened = evaluate("canary", None, 300, TARGET, [member(), member("c2")], T0 + timedelta(seconds=500))
    assert (reopened.state, reopened.gate_since) == ("canary", T0 + timedelta(seconds=500))


def test_a_temporary_nack_changes_no_state_and_does_not_hold_a_gate_that_active_keeps_open() -> None:
    # A NACK carried by a node already on the target does not hold the gate: `evaluate` reads `active`,
    # not `result`, for the gate. Spec-consistent because the combination cannot occur in the C2/C3
    # flow (`is_new` never resends the key a node runs; a fence's new epoch makes `active` differ).
    fields: dict[str, object] = {"result": "nack", "errors": (("RELOAD_BUSY", ""),), "active": TARGET}
    held = evaluate("canary", T0, 300, TARGET, [member(), member("c2", **fields)], T0 + timedelta(seconds=299))
    assert (held.state, held.gate_since, held.halt_reason) == ("canary", T0, ())
    promoted = evaluate("canary", T0, 300, TARGET, [member(), member("c2", **fields)], T0 + timedelta(seconds=300))
    assert (promoted.state, promoted.gate_since) == ("promoted", T0)


def test_restart_required_blocks_and_an_ack_returns_to_canary() -> None:
    restart = member("c2", active=BASELINE, result="nack", errors=(("RESTART_REQUIRED", "/spec/listeners/0/address"),))
    blocked = evaluate("canary", T0, 300, TARGET, [member(), restart], T0 + timedelta(seconds=10))
    assert (blocked.state, blocked.gate_since, blocked.halt_reason) == ("blocked", None, ())
    still = evaluate("blocked", None, 300, TARGET, [member(), restart], T0 + timedelta(seconds=20))
    assert still.state == "blocked"
    acked = evaluate("blocked", None, 300, TARGET, [member(), member("c2", result="ack")], T0 + timedelta(seconds=30))
    assert (acked.state, acked.gate_since) == ("canary", T0 + timedelta(seconds=30))


@pytest.mark.parametrize("soak", [0, 300])
def test_a_blocked_rollout_whose_blockers_are_gone_returns_to_canary_and_is_never_promoted_in_that_step(soak: int) -> None:
    """§4.3 promotes automatically only from `canary`, so even a zero soak (the gate has held for 0 s
    at once) takes two evaluations: blocked -> canary, then canary -> promoted."""
    members = [member(), member("c2", result="ack")]
    returned = evaluate("blocked", None, soak, TARGET, members, T0)
    assert (returned.state, returned.gate_since) == ("canary", T0)
    kept = evaluate("blocked", T0 - timedelta(seconds=1000), soak, TARGET, members, T0)
    assert (kept.state, kept.gate_since) == ("canary", T0 - timedelta(seconds=1000)), "a gate that held keeps its start"
    closed = evaluate("blocked", None, soak, TARGET, [member(connected=False)], T0)
    assert (closed.state, closed.gate_since) == ("canary", None)
    again = evaluate("canary", returned.gate_since, soak, TARGET, members, T0 + timedelta(seconds=soak))
    assert again.state == "promoted"


@pytest.mark.parametrize("state", ["canary", "blocked"])
def test_a_permanent_nack_halts_with_every_error_and_the_first_offender(state: str) -> None:
    members = [
        member("c3", active=BASELINE, result="nack", errors=(("RESTART_REQUIRED", "/spec/listeners/0/address"), ("TLS_UNAVAILABLE", "/spec/backends/0/tls/ca_file"))),
        member("c1", active=BASELINE, result="nack", errors=(("GENERATION_STALE", ""),)),
        member("c2", active=BASELINE, result="nack", errors=(("RESTART_REQUIRED", ""),)),
    ]
    halted = evaluate(state, None, 300, TARGET, members, T0)
    assert halted.state == "halted" and halted.gate_since is None
    assert halted.halt_reason == (
        {"node_id": "c1", "code": "GENERATION_STALE", "pointer": ""},
        {"node_id": "c3", "code": "RESTART_REQUIRED", "pointer": "/spec/listeners/0/address"},
        {"node_id": "c3", "code": "TLS_UNAVAILABLE", "pointer": "/spec/backends/0/tls/ca_file"},
    )
    assert (halted.offender, halted.error_codes) == ("c1", ("GENERATION_STALE",))


def test_an_incompatible_cohort_node_halts_with_capability_missing() -> None:
    halted = evaluate("canary", T0, 300, TARGET, [member(), member("c2", active=None, missing=("managed_staleness",))], T0)
    assert halted.state == "halted"
    assert halted.halt_reason == ({"node_id": "c2", "code": "CAPABILITY_MISSING", "pointer": ""},)
    assert (halted.offender, halted.error_codes) == ("c2", ("CAPABILITY_MISSING",))


def test_halt_reasons_are_capped_and_a_nack_without_codes_is_permanent() -> None:
    many = tuple((f"CODE_{n}", f"/p/{n}") for n in range(250))
    halted = evaluate("canary", None, 300, TARGET, [member(result="nack", errors=many, active=None)], T0)
    assert len(halted.halt_reason) == plan.MAX_HALT_REASONS
    bare = evaluate("canary", None, 300, TARGET, [member(result="nack", errors=(), active=None)], T0)
    assert bare.halt_reason == ({"node_id": "c1", "code": "", "pointer": ""},)


@pytest.mark.parametrize("state", ["halted", "promoted", "superseded"])
def test_only_canary_and_blocked_are_evaluated(state: str) -> None:
    result = evaluate(state, None, 0, TARGET, [member()], T0)
    assert (result.state, result.gate_since) == (state, None)
