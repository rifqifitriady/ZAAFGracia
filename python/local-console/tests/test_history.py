from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from zaaf_console.history import (
    MAX_ROUTES_PER_HOUR,
    OTHER_ROUTE,
    TOTAL_ROUTE,
    HistoryStore,
    HistoryUnavailable,
    HourRow,
    Increase,
)

HOUR = 3600
H = 100 * HOUR  # an arbitrary hour start, in epoch seconds


@pytest.fixture
def store(tmp_path: Path) -> HistoryStore:
    return HistoryStore(tmp_path / "traffic-history.sqlite")


def test_the_file_is_created_private_and_a_looser_file_is_tightened(tmp_path: Path) -> None:
    path = tmp_path / "traffic-history.sqlite"
    HistoryStore(path).add(H, {"a": Increase(1, 0, 0)}, 60)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    os.chmod(path, 0o644)
    HistoryStore(path).add(H, {"a": Increase(1, 0, 0)}, 60)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_history_file_that_is_a_symlink_is_refused_and_its_target_is_left_alone(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.txt"
    target.write_bytes(b"not a history file")
    os.chmod(target, 0o644)
    path = tmp_path / "traffic-history.sqlite"
    path.symlink_to(target)
    store = HistoryStore(path)
    with pytest.raises(HistoryUnavailable):
        store.add(H, {"a": Increase(1, 0, 0)}, 60)
    with pytest.raises(HistoryUnavailable):
        store.read(0, TOTAL_ROUTE)
    assert target.read_bytes() == b"not a history file"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_a_journal_that_is_a_symlink_is_not_written_through(tmp_path: Path) -> None:
    path = tmp_path / "traffic-history.sqlite"
    store = HistoryStore(path)
    store.add(H, {"a": Increase(1, 0, 0)}, 60)
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"keep me")
    os.chmod(victim, 0o644)
    (tmp_path / "traffic-history.sqlite-journal").symlink_to(victim)
    with pytest.raises(HistoryUnavailable):
        store.add(H, {"a": Increase(1, 0, 0)}, 60)
    assert victim.read_bytes() == b"keep me"
    assert stat.S_IMODE(victim.stat().st_mode) == 0o644


def test_an_interval_is_stored_for_its_route_and_in_the_total_row(store: HistoryStore) -> None:
    store.add(H, {"orders": Increase(10, 2, 1), "site": Increase(5, 0, 0)}, 60)
    assert store.read(0, TOTAL_ROUTE) == [HourRow(H, 15, 2, 1, 60)]
    assert store.read(0, "orders") == [HourRow(H, 10, 2, 1, 60)]
    assert store.read(0, "site") == [HourRow(H, 5, 0, 0, 60)]


def test_a_route_without_traffic_in_a_covered_hour_reads_as_zero_not_as_missing(store: HistoryStore) -> None:
    store.add(H, {"orders": Increase(10, 0, 0)}, 60)
    assert store.read(0, "site") == [HourRow(H, 0, 0, 0, 60)]


def test_intervals_in_one_hour_add_up(store: HistoryStore) -> None:
    store.add(H, {"orders": Increase(10, 1, 1)}, 60)
    store.add(H, {"orders": Increase(7, 0, 2)}, 60)
    assert store.read(0, "orders") == [HourRow(H, 17, 1, 3, 120)]
    assert store.read(0, TOTAL_ROUTE) == [HourRow(H, 17, 1, 3, 120)]


def test_an_hour_with_coverage_but_no_traffic_still_exists(store: HistoryStore) -> None:
    store.add(H, {}, 60)
    assert store.read(0, TOTAL_ROUTE) == [HourRow(H, 0, 0, 0, 60)]
    assert store.routes(0) == []


def test_a_route_with_no_increase_gets_no_row_of_its_own(store: HistoryStore) -> None:
    store.add(H, {"quiet": Increase(0, 0, 0), "busy": Increase(3, 0, 0)}, 60)
    assert store.routes(0) == ["busy"]


def test_read_gives_ascending_covered_hours_from_the_start_hour_on(store: HistoryStore) -> None:
    store.add(H + 2 * HOUR, {"a": Increase(3, 0, 0)}, 60)
    store.add(H, {"a": Increase(1, 0, 0)}, 60)
    store.add(H + HOUR, {"a": Increase(2, 0, 0)}, 0)  # no coverage: not an hour of the chart
    assert [row.hour_utc for row in store.read(0, TOTAL_ROUTE)] == [H, H + 2 * HOUR]
    assert [row.hour_utc for row in store.read(H + HOUR, TOTAL_ROUTE)] == [H + 2 * HOUR]


def test_routes_lists_every_id_seen_since_the_start_hour_including_the_fold_id(store: HistoryStore) -> None:
    store.add(H, {"b": Increase(1, 0, 0), "a": Increase(1, 0, 0)}, 60)
    store.add(H + HOUR, {"c": Increase(1, 0, 0)}, 60)
    assert store.routes(0) == ["a", "b", "c"]
    assert store.routes(H + HOUR) == ["c"]


def test_routes_over_the_hourly_limit_fold_into_the_other_id_and_the_total_stays_exact(store: HistoryStore) -> None:
    many = {f"r{i:04d}": Increase(1, 0, 0) for i in range(MAX_ROUTES_PER_HOUR + 5)}
    store.add(H, many, 60)
    ids = store.routes(0)
    assert len(ids) == MAX_ROUTES_PER_HOUR + 1
    assert OTHER_ROUTE in ids
    assert "r0999" in ids and "r1000" not in ids
    assert store.read(0, "r1000")[0].requests == 0
    assert store.read(0, OTHER_ROUTE) == [HourRow(H, 5, 0, 0, 60)]
    assert store.read(0, TOTAL_ROUTE)[0].requests == MAX_ROUTES_PER_HOUR + 5


def test_busiest_routes_keep_their_own_row_when_the_limit_is_reached(store: HistoryStore) -> None:
    many = {f"r{i:04d}": Increase(1, 0, 0) for i in range(MAX_ROUTES_PER_HOUR)}
    many["zzzz"] = Increase(500, 0, 0)
    store.add(H, many, 60)
    assert store.read(0, "zzzz")[0].requests == 500
    assert store.read(0, "r0999")[0].requests == 0
    assert store.read(0, OTHER_ROUTE) == [HourRow(H, 1, 0, 0, 60)]


def test_a_route_already_in_the_hour_keeps_its_own_row_when_the_limit_is_reached(store: HistoryStore) -> None:
    store.add(H, {f"r{i:04d}": Increase(1, 0, 0) for i in range(MAX_ROUTES_PER_HOUR + 5)}, 60)
    store.add(H, {"r0007": Increase(2, 0, 0), "zzz": Increase(3, 0, 0)}, 60)
    assert store.read(0, "r0007")[0].requests == 3
    assert store.read(0, OTHER_ROUTE)[0].requests == 8  # 5 from the first call, 3 from "zzz"


def test_the_limit_is_per_hour(store: HistoryStore) -> None:
    store.add(H, {f"r{i:04d}": Increase(1, 0, 0) for i in range(MAX_ROUTES_PER_HOUR)}, 60)
    assert OTHER_ROUTE not in store.routes(0)  # exactly the limit folds nothing
    store.add(H + HOUR, {"fresh": Increase(1, 0, 0)}, 60)
    assert store.read(H + HOUR, "fresh") == [HourRow(H + HOUR, 1, 0, 0, 60)]


def test_the_total_row_and_the_fold_id_do_not_count_toward_the_limit(store: HistoryStore) -> None:
    store.add(H, {f"r{i:04d}": Increase(1, 0, 0) for i in range(MAX_ROUTES_PER_HOUR - 2)}, 60)
    store.add(H, {"n1": Increase(1, 0, 0), "n2": Increase(1, 0, 0)}, 60)
    assert OTHER_ROUTE not in store.routes(0)
    assert store.read(0, "n1")[0].requests == 1
    assert store.read(0, "n2")[0].requests == 1
    assert len(store.routes(0)) == MAX_ROUTES_PER_HOUR


def test_an_existing_fold_row_does_not_use_up_a_slot(store: HistoryStore) -> None:
    store.add(H, {OTHER_ROUTE: Increase(1, 0, 0)}, 60)
    store.add(H, {f"r{i:04d}": Increase(1, 0, 0) for i in range(MAX_ROUTES_PER_HOUR)}, 60)
    assert len(store.routes(0)) == MAX_ROUTES_PER_HOUR + 1  # 1000 own ids plus the fold id
    assert store.read(0, OTHER_ROUTE)[0].requests == 1  # nothing extra folded


def test_a_count_or_route_id_the_database_cannot_hold_is_unavailable_and_stores_nothing(store: HistoryStore) -> None:
    with pytest.raises(HistoryUnavailable):
        store.add(H, {"a": Increase(2**70, 0, 0)}, 60)  # OverflowError from sqlite3
    with pytest.raises(HistoryUnavailable):
        store.add(H, {"\ud800": Increase(1, 0, 0)}, 60)  # UnicodeEncodeError from sqlite3
    assert store.read(0, TOTAL_ROUTE) == []


def test_the_two_reserved_ids_never_become_a_route_of_their_own(store: HistoryStore) -> None:
    store.add(H, {TOTAL_ROUTE: Increase(4, 0, 0), OTHER_ROUTE: Increase(1, 0, 0)}, 60)
    assert store.read(0, TOTAL_ROUTE) == [HourRow(H, 5, 0, 0, 60)]
    assert store.read(0, OTHER_ROUTE) == [HourRow(H, 5, 0, 0, 60)]
    assert store.routes(0) == [OTHER_ROUTE]


def test_prune_deletes_only_hours_before_the_given_hour(store: HistoryStore) -> None:
    for offset in (0, 1, 2):
        store.add(H + offset * HOUR, {"a": Increase(1, 0, 0)}, 60)
    store.prune(H + HOUR)
    assert [row.hour_utc for row in store.read(0, TOTAL_ROUTE)] == [H + HOUR, H + 2 * HOUR]
    assert store.routes(0) == ["a"]


def test_a_path_that_cannot_be_opened_is_unavailable_not_a_crash(tmp_path: Path) -> None:
    broken = HistoryStore(tmp_path)  # a directory, not a file
    calls = (
        lambda: broken.add(H, {}, 60),
        lambda: broken.prune(0),
        lambda: broken.read(0, TOTAL_ROUTE),
        lambda: broken.routes(0),
    )
    for call in calls:
        with pytest.raises(HistoryUnavailable):
            call()


def test_a_file_that_is_not_a_database_is_unavailable(tmp_path: Path) -> None:
    path = tmp_path / "traffic-history.sqlite"
    path.write_bytes(b"this is not an sqlite file at all, just bytes " * 40)
    with pytest.raises(HistoryUnavailable):
        HistoryStore(path).read(0, TOTAL_ROUTE)
