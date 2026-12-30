"""The lane rules of spec 5.2 without a stream, a database or a clock."""

from __future__ import annotations

import pytest

from gateway_control.distributor import credential_lane as lane_module
from gateway_control.distributor.credential_lane import FullGate, Head, Lane, Lanes

HEAD = Head(epoch=1, generation=10, checked_at=100.0)


def test_a_node_that_holds_nothing_gets_a_full_set_then_waits_for_the_result() -> None:
    lane = Lane("partners")
    assert lane.plan(100.0, HEAD) == "full"
    lane.sent("full", 1, 10, 100.0)
    assert lane.plan(200.0, HEAD) is None  # one unacknowledged message per key set
    assert lane.on_result(1, 10, True, [], 101.0).kind == "acked" and lane.held == (1, 10)


def test_behind_means_one_delta_and_far_behind_or_other_epoch_means_a_full_set() -> None:
    lane = Lane("partners", held=(1, 7))
    assert lane.plan(100.0, HEAD) == "delta"
    assert Lane("p", held=(1, 10 - lane_module.WINDOW_GENERATIONS - 1)).plan(100.0, HEAD) == "full"
    assert Lane("p", held=(0, 9)).plan(100.0, HEAD) == "full"  # another epoch
    assert Lane("p", held=(1, 99)).plan(100.0, HEAD) == "full"  # newer than the database: a restore


def test_writes_are_spaced_by_500_ms() -> None:
    lane = Lane("partners", held=(1, 7))
    lane.sent("delta", 1, 8, 100.0)
    lane.on_result(1, 8, True, [], 100.1)
    assert lane.plan(100.2, HEAD) is None and lane.plan(100.6, HEAD) == "delta"


def test_a_current_node_gets_a_beacon_every_ten_seconds_while_the_database_answers() -> None:
    lane = Lane("partners", held=(1, 10))
    assert lane.plan(100.0, HEAD) == "beacon"
    lane.sent("beacon", 1, 10, 100.0)
    assert lane.in_flight is None  # a beacon has no result
    assert lane.plan(105.0, Head(1, 10, 104.0)) is None and lane.plan(110.5, Head(1, 10, 110.0)) == "beacon"
    assert lane.plan(125.0, Head(1, 10, 100.0)) is None  # the head is 25 s old: nothing proves the database is up


def test_the_nack_table() -> None:
    def after(kind: str, code: str) -> tuple[Lane, str]:
        lane = Lane("p", held=(1, 7))
        lane.sent(kind, 1, 10, 100.0)
        return lane, lane.on_result(1, 10, False, [code], 100.1).kind

    lane, kind = after("delta", "CREDENTIAL_BASE_MISMATCH")
    assert kind == "resync" and lane.plan(101.0, HEAD) == "full"
    lane, kind = after("delta", "CREDENTIAL_SET_INVALID")
    assert kind == "resync" and lane.plan(101.0, HEAD) == "full"
    lane, kind = after("full", "CREDENTIAL_SET_INVALID")
    assert kind == "close"
    for code in ("GENERATION_CONFLICT", "EPOCH_STALE", "CREDENTIAL_SET_TOO_LARGE", "SOMETHING_NEW"):
        lane, kind = after("full", code)
        assert kind == "blocked" and lane.plan(500.0, HEAD) is None
        assert lane.plan(500.0, Head(1, 11, 500.0)) is not None  # a newer generation is tried
    lane, kind = after("full", "NOT_READY")
    assert kind == "retry" and lane.plan(100.5, HEAD) is None and lane.plan(101.2, HEAD) == "delta"
    lane.sent("delta", 1, 10, 101.2)
    lane.on_result(1, 10, False, ["NOT_READY"], 101.3)
    assert lane.retry_at == pytest.approx(103.3)  # 1 s, then 2 s


def test_a_newer_generation_cancels_the_back_off_of_a_temporary_nack() -> None:
    lane = Lane("p", held=(1, 10))
    t = 0.0
    for _ in range(8):  # NOT_READY again and again: 1, 2, 4 ... 60 s
        lane.sent("delta", 1, 11, t)
        lane.on_result(1, 11, False, ["NOT_READY"], t)
        t = lane.retry_at
    lane.sent("delta", 1, 11, t)
    lane.on_result(1, 11, False, ["NOT_READY"], t)
    assert lane.retry_at - t == 60.0
    assert lane.plan(t + 1.0, Head(1, 11, t + 1.0)) is None and lane.due(t + 1.0, Head(1, 11, t + 1.0)) == t + 60.0
    revoked = Head(1, 12, t + 1.0)  # a revocation commits: it does not wait out the back-off of generation 11
    assert lane.plan(t + 1.0, revoked) == "delta" and lane.due(t + 1.0, revoked) == t + 0.5
    lane.sent("delta", 1, 12, t + 1.0)
    lane.on_result(1, 12, False, ["NOT_READY"], t + 1.0)
    assert lane.retry_at == t + 2.0  # the back-off of the newer generation starts again at 1 s


def test_a_result_that_matches_nothing_is_ignored() -> None:
    lane = Lane("partners")
    assert lane.on_result(1, 10, True, [], 1.0).kind == "unexpected"
    lane.sent("full", 1, 10, 1.0)
    assert lane.on_result(1, 9, True, [], 1.0).kind == "unexpected" and lane.in_flight is not None


def test_no_result_within_120_seconds_expires_the_lane() -> None:
    lane = Lane("partners")
    lane.sent("full", 1, 10, 100.0)
    assert not lane.expired(219.9) and lane.expired(220.0) and lane.deadline() == 220.0


def test_the_first_snapshot_that_declares_a_key_set_waits_until_the_stream_holds_it() -> None:
    lanes = Lanes(True, reported={"partners": (1, 4)})
    lanes.declare({"partners", "internal"}, {"partners": Head(1, 5, 0.0), "internal": Head(1, 2, 0.0)})
    assert not lanes.ready({"partners", "internal"})
    lanes.lanes["partners"].held = (1, 5)
    assert lanes.ready({"partners"}) and not lanes.ready({"partners", "internal"})
    lanes.lanes["internal"].held = (1, 2)
    assert lanes.ready({"partners", "internal"}) and lanes.ready(set())
    lanes.declare({"partners"}, {})
    assert "internal" not in lanes.lanes  # least privilege: a key set that is no longer declared is dropped
    assert not Lanes(False).ready({"partners"}) and Lanes(False).ready(set())


def test_a_later_snapshot_does_not_wait_for_a_key_set_the_stream_already_holds() -> None:
    lanes = Lanes(True)
    lanes.declare({"partners"}, {"partners": Head(1, 5, 0.0)})
    lane = lanes.lanes["partners"]
    lane.sent("full", 1, 5, 0.0)
    lane.on_result(1, 5, True, [], 0.1)
    assert lanes.ready({"partners"})
    newer = Head(1, 6, 1.0)  # the key set moves on and the node refuses its newest generation for good
    lane.sent(lane.plan(1.0, newer) or "", 1, 6, 1.0)
    assert lane.on_result(1, 6, False, ["CREDENTIAL_SET_TOO_LARGE"], 1.1).kind == "blocked"
    lanes.declare({"partners"}, {"partners": newer})  # the next revision that declares it
    assert lanes.ready({"partners"})  # it is not held back by that generation; the node's own check stays the net


def test_the_gate_lets_sixteen_full_sets_through_oldest_first() -> None:
    gate = FullGate()
    tickets = [(f"node-{i}", "partners") for i in range(20)]
    assert [gate.acquire(t) for t in tickets] == [True] * 16 + [False] * 4
    assert gate.acquire(tickets[16]) is False
    gate.release(tickets[0])
    assert gate.acquire(tickets[19]) is False  # it asked last
    assert gate.acquire(tickets[16]) is True
    gate.release_all("node-17")  # a stream that ended leaves the queue
    gate.release(tickets[1])
    assert gate.acquire(tickets[18]) is True and gate.acquire(tickets[19]) is False


def test_a_set_the_node_reports_counts_only_when_it_can_be_this_databases() -> None:
    lanes = Lanes(True, reported={"other-epoch": (7, 3), "future": (1, 90), "behind": (1, 3), "same": (1, 5)})
    heads = {k: Head(1, 5, 0.0) for k in lanes.reported}
    lanes.declare(set(heads), heads)
    assert lanes.lanes["other-epoch"].held is None and lanes.lanes["future"].held is None  # a full set is owed, nothing is trusted
    assert lanes.lanes["behind"].held == (1, 3) and lanes.lanes["same"].held == (1, 5)
    assert lanes.ready({"same"}) and not lanes.ready({"behind"}) and not lanes.ready({"future"}) and not lanes.ready({"other-epoch"})
    for name in ("other-epoch", "future"):
        assert lanes.lanes[name].plan(100.0, heads[name]) == "full"
    assert lanes.lanes["behind"].plan(100.0, heads["behind"]) == "delta"


def test_a_key_set_is_ready_only_in_the_epoch_it_is_needed_in_and_never_when_the_database_has_none() -> None:
    lanes = Lanes(True)
    lanes.declare({"partners"}, {"partners": Head(1, 5, 0.0)})
    lanes.lanes["partners"].held = (1, 9)  # past the needed generation: a node that already has more is ready
    assert lanes.ready({"partners"})
    lanes.declare({"partners"}, {"partners": Head(2, 1, 0.0)})  # a restore: another epoch, a lower generation
    assert not lanes.ready({"partners"})
    lanes.lanes["partners"].held = (2, 1)
    assert lanes.ready({"partners"})
    unknown = Lanes(True, reported={"gone": (1, 4)})
    unknown.declare({"gone"}, {"gone": None})  # the database has no such key set
    assert not unknown.ready({"gone"})


def test_a_fence_that_raises_the_epoch_after_a_snapshot_was_declared_does_not_hold_the_snapshot() -> None:
    """The snapshot is declared while the head still carries the old epoch; the fence moves the head afterwards and the
    node acknowledges the fenced set. What it holds is newer than what was needed, so the snapshot may go."""
    lanes = Lanes(True)
    lanes.declare({"k"}, {"k": Head(1, 5, 0.0)})
    assert lanes.needed == {"k": (1, 5)} and not lanes.ready({"k"})
    fenced = Head(2, 5, 1.0)
    lane = lanes.lanes["k"]
    assert lane.plan(1.0, fenced) == "full"
    lane.sent("full", 2, 5, 1.0)
    assert lane.on_result(2, 5, True, [], 1.1).kind == "acked"
    assert lane.held == (2, 5) and lanes.needed == {"k": (1, 5)}
    assert lanes.ready({"k"})
    lane.held = (1, 4)  # an older epoch, or the old epoch below the need, is still not enough
    assert not lanes.ready({"k"})


def test_a_key_set_declared_again_after_its_lane_was_dropped_starts_from_nothing_held() -> None:
    lanes = Lanes(True, reported={"partners": (1, 10)})  # the Hello: the node holds the newest generation
    lanes.declare({"partners"}, {"partners": HEAD})
    assert lanes.lanes["partners"].held == (1, 10) and lanes.ready({"partners"})
    assert lanes.declare(set(), {}) == ["partners"]  # a revision without it: the node lets the set go
    lanes.declare({"partners"}, {"partners": HEAD})  # declared again (a rollback), the set unchanged
    lane = lanes.lanes["partners"]
    assert lane.held is None and not lanes.ready({"partners"})  # the Hello is no longer what the node holds
    assert lane.plan(100.0, HEAD) == "full"


def test_a_reported_key_set_the_stream_does_not_declare_is_not_taken_as_held_when_declared_later() -> None:
    lanes = Lanes(True, reported={"partners": (1, 10)})  # the node reconnects during a rollout that removes partners
    lanes.declare({"internal"}, {"internal": Head(1, 2, 0.0)})  # so it gets no lane, and the node lets the set go
    lanes.declare({"partners", "internal"}, {"partners": HEAD, "internal": Head(1, 2, 0.0)})  # a rollback declares it again
    lane = lanes.lanes["partners"]
    assert lane.held is None and not lanes.ready({"partners"}) and lane.plan(100.0, HEAD) == "full"


def test_declaring_returns_the_lanes_it_drops() -> None:
    lanes = Lanes(True)
    lanes.declare({"a", "b"}, {})
    assert sorted(lanes.declare({"a"}, {})) == ["b"]
    assert Lanes(False).declare({"a"}, {}) == []


def test_the_gate_forgets_a_ticket_that_leaves_and_keeps_the_rest_in_order() -> None:
    gate = FullGate()
    for n in range(16):
        assert gate.acquire((f"held-{n}", "k"))
    waiting = [(f"wait-{n}", "k") for n in range(3)]
    assert [gate.acquire(t) for t in waiting] == [False] * 3
    gate.release(waiting[0])  # a lane that no longer wants a full set
    gate.release(("held-0", "k"))
    assert gate.acquire(waiting[2]) is False  # wait-1 asked first
    assert gate.acquire(waiting[1]) is True and gate.acquire(waiting[2]) is False
    gate.release_all("held-1")
    assert gate.acquire(waiting[2]) is True
    assert len(gate.holding) == 16 and not gate.queue


def test_withdrawing_leaves_the_line_but_keeps_a_place_being_written_with() -> None:
    gate = FullGate()
    for n in range(lane_module.FULL_SEND_LIMIT):
        assert gate.acquire((f"held-{n}", "k"))
    assert gate.acquire(("stale", "k")) is False and gate.acquire(("next", "k")) is False
    gate.withdraw(("stale", "k"))  # its lane no longer asks for a full set
    gate.withdraw(("held-0", "k"))
    assert ("held-0", "k") in gate.holding  # a set being written keeps its place until the write ends
    gate.release(("held-0", "k"))
    assert gate.acquire(("next", "k")) is True
