"""Session and registry rules that need no stream: epochs, revisions, what a node lacks, and what a
registry does with a view."""

from __future__ import annotations

from uuid import UUID

from gateway_distributor import codes, sessions
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.sessions import Session, SessionRegistry
from gateway_distributor.testing import MemoryView, snapshot_of

SET = UUID(int=7)
OTHER = UUID(int=8)


def session(node_id: str, set_id: UUID = SET) -> Session:
    return Session(node_id, set_id, None, None, "test")  # type: ignore[arg-type]


def test_an_epoch_is_decimal_without_leading_zeros() -> None:
    assert sessions.parse_epoch("12") == 12
    assert [sessions.parse_epoch(t) for t in ("", "0", "01", "-1", "9223372036854775808", "１")] == [None] * 6


def test_a_revision_of_another_set_reports_nothing() -> None:
    good = pb.Revision(snapshot_id=f"{SET}/2/3", epoch="2", generation=3, payload_sha256=b"x" * 32)
    other = pb.Revision(snapshot_id=f"{OTHER}/2/3", epoch="2", generation=3, payload_sha256=b"x" * 32)
    assert sessions.revision_of(good, SET) == (2, 3, b"x" * 32)
    assert sessions.revision_of(other, SET) == (None, None, None)
    assert sessions.revision_of(None, SET) == (None, None, None)


def test_what_a_node_lacks_is_its_missing_capabilities_or_the_format() -> None:
    hello = pb.Hello(supported_payload_formats=[sessions.PAYLOAD_FORMAT], capabilities=["routing"])
    assert sessions.missing_for(snapshot_of(SET, 1, required=("routing",)), hello) == []
    assert sessions.missing_for(snapshot_of(SET, 1, required=("routing", "managed")), hello) == ["managed"]
    assert sessions.missing_for(snapshot_of(SET, 1, required=()), pb.Hello()) == ["payload_format"]


def test_the_temporary_codes_are_those_the_node_reports_for_a_busy_reload_or_a_key_set_on_its_way() -> None:
    assert sessions.TEMPORARY_NACK_CODES is codes.TEMPORARY_NACK_CODES
    assert codes.TEMPORARY_NACK_CODES == {"RELOAD_BUSY", "PREPARE_TIMEOUT", "NOT_READY", "CREDENTIALS_PENDING"}


def test_the_retry_delay_doubles_to_a_ceiling_and_a_newer_snapshot_resets_it() -> None:
    mine = session("edge-1")
    snapshot = snapshot_of(SET, 1)
    delays = []
    for _ in range(9):
        mine.schedule_retry(snapshot, 0.0)
        delays.append(mine.retry_at)
    assert delays == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]
    mine.reset_retry()
    mine.schedule_retry(snapshot, 0.0)
    assert mine.retry_at == 1.0


def test_a_registry_offers_each_stream_of_the_set_its_own_snapshot() -> None:
    registry = SessionRegistry()
    one, two = snapshot_of(SET, 1), snapshot_of(SET, 2)
    first, second, foreign = session("edge-1"), session("edge-2"), session("edge-9", OTHER)
    for each in (first, second, foreign):
        registry.add(each)
    registry.offer(MemoryView(SET, default=two, per_node={"edge-2": one}))
    assert (first.offered, second.offered, foreign.offered) == (two, one, None)


def test_a_retract_cancels_a_retry_that_is_no_longer_the_nodes_desired_snapshot() -> None:
    registry = SessionRegistry()
    one, two = snapshot_of(SET, 1), snapshot_of(SET, 2)
    kept, dropped, cleared = session("edge-1"), session("edge-2"), session("edge-3")
    for each, retry in ((kept, two), (dropped, one), (cleared, two)):
        each.schedule_retry(retry, 0.0)
        registry.add(each)
    registry.retract(SET, MemoryView(SET, default=two))
    assert (kept.retry, dropped.retry) == (two, None)
    registry.retract(SET, None)
    assert cleared.retry is None


def test_the_newest_offer_wins_and_queues_one_event() -> None:
    mine = session("edge-1")
    mine.offer(snapshot_of(SET, 1))
    mine.offer(snapshot_of(SET, 3))
    mine.offer(snapshot_of(SET, 2))
    assert mine.events.qsize() == 1
    taken = mine.take_offer()
    assert taken is not None and taken.generation == 3
    assert mine.take_offer() is None


def test_a_retract_to_the_nodes_old_revision_replaces_the_offer_the_loop_has_not_taken() -> None:
    mine = session("edge-1")
    mine.offer(snapshot_of(SET, 2))  # offered but not taken by the stream's loop yet
    old = snapshot_of(SET, 1)
    mine.retract(old)  # a restore: the node's desired revision is the old one again
    assert mine.offered is old
    assert mine.take_offer() is old


def test_a_retract_of_the_whole_plan_drops_the_offer_too() -> None:
    mine = session("edge-1")
    mine.offer(snapshot_of(SET, 2))
    mine.retract(None)
    assert mine.take_offer() is None


def test_a_retract_to_the_revision_that_is_offered_leaves_the_offer_alone() -> None:
    mine = session("edge-1")
    offered = snapshot_of(SET, 2)
    mine.offer(offered)
    mine.retract(snapshot_of(SET, 2))  # the same revision, another object: the key decides
    assert mine.offered is offered
    assert mine.take_offer() is offered


def test_an_offer_after_a_retract_is_kept_and_the_loop_is_woken_for_it() -> None:
    mine = session("edge-1")
    mine.offer(snapshot_of(SET, 2))
    mine.retract(snapshot_of(SET, 1))
    newer = snapshot_of(SET, 3)
    mine.offer(newer)
    assert mine.take_offer() is newer
    kinds = []
    while not mine.events.empty():
        kinds.append(mine.events.get_nowait()[0])
    assert "snapshot" in kinds
