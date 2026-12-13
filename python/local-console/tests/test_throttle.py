from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from conftest import FakeClock

from zaaf_console.throttle import MAX_TRACKED_USERNAMES, LoginThrottle


def test_five_failures_lock_the_username_for_30_seconds(clock: FakeClock) -> None:
    throttle = LoginThrottle(clock)
    for _ in range(4):
        throttle.record_failure("admin")
    assert throttle.retry_after("admin") is None
    throttle.record_failure("admin")
    assert throttle.retry_after("admin") == 30
    assert throttle.retry_after("ADMIN") == 30  # same username, different case
    assert throttle.retry_after("other") is None
    clock.advance(29.5)
    assert throttle.retry_after("admin") == 1
    clock.advance(0.5)
    assert throttle.retry_after("admin") is None


def test_lock_expiry_starts_a_fresh_count(clock: FakeClock) -> None:
    throttle = LoginThrottle(clock)
    for _ in range(5):
        throttle.record_failure("admin")
    clock.advance(30)
    assert throttle.retry_after("admin") is None
    throttle.record_failure("admin")
    assert throttle.retry_after("admin") is None


def test_success_resets_the_count(clock: FakeClock) -> None:
    throttle = LoginThrottle(clock)
    for _ in range(4):
        throttle.record_failure("admin")
    throttle.record_success("admin")
    throttle.record_failure("admin")
    assert throttle.retry_after("admin") is None


def test_expired_lock_is_forgotten_without_a_retry_after_call(clock: FakeClock) -> None:
    throttle = LoginThrottle(clock)
    for _ in range(5):
        throttle.record_failure("admin")
    clock.advance(30)
    throttle.record_failure("admin")  # no retry_after() between expiry and this failure
    assert throttle.retry_after("admin") is None


def test_partial_count_is_forgotten_after_the_failure_window(clock: FakeClock) -> None:
    throttle = LoginThrottle(clock)
    for _ in range(4):
        throttle.record_failure("admin")
    clock.advance(30)
    throttle.record_failure("admin")  # would be the fifth, but the first four are stale
    assert throttle.retry_after("admin") is None
    for _ in range(3):
        throttle.record_failure("admin")
    assert throttle.retry_after("admin") is None
    throttle.record_failure("admin")
    assert throttle.retry_after("admin") == 30


def test_failures_inside_the_window_keep_accumulating(clock: FakeClock) -> None:
    throttle = LoginThrottle(clock)
    for _ in range(4):
        throttle.record_failure("admin")
        clock.advance(20)  # each gap is shorter than the window
    throttle.record_failure("admin")
    assert throttle.retry_after("admin") == 30


def test_flooding_other_usernames_cannot_erase_a_recent_partial_count(clock: FakeClock) -> None:
    throttle = LoginThrottle(clock)
    for _ in range(4):
        throttle.record_failure("admin")
    for i in range(MAX_TRACKED_USERNAMES * 2):
        throttle.record_failure(f"user-{i}")
    throttle.record_failure("admin")
    assert throttle.retry_after("admin") == 30


def test_stale_entries_are_evicted_so_the_table_stays_bounded(clock: FakeClock) -> None:
    throttle = LoginThrottle(clock)
    for i in range(MAX_TRACKED_USERNAMES):
        throttle.record_failure(f"user-{i}")
    clock.advance(30)
    throttle.record_failure("fresh")
    assert len(throttle._entries) == 1


def test_begin_attempt_reserves_the_attempt_and_the_fifth_locks_at_once(clock: FakeClock) -> None:
    throttle = LoginThrottle(clock)
    for _ in range(5):
        assert throttle.begin_attempt("admin") is None  # five verifications may run
    assert throttle.begin_attempt("admin") == 30  # the sixth is refused before any verification
    assert throttle.begin_attempt("ADMIN") == 30
    assert throttle.begin_attempt("other") is None
    clock.advance(30)
    assert throttle.begin_attempt("admin") is None  # lock expired: a fresh count


def test_record_success_clears_reserved_attempts(clock: FakeClock) -> None:
    throttle = LoginThrottle(clock)
    for _ in range(4):
        assert throttle.begin_attempt("admin") is None
    throttle.record_success("admin")
    for _ in range(5):
        assert throttle.begin_attempt("admin") is None
    assert throttle.begin_attempt("admin") == 30


def test_begin_attempt_is_atomic_under_threads(clock: FakeClock) -> None:
    throttle = LoginThrottle(clock)
    barrier = threading.Barrier(40)

    def attempt(_: int) -> int | None:
        barrier.wait()
        return throttle.begin_attempt("admin")

    with ThreadPoolExecutor(40) as pool:
        results = list(pool.map(attempt, range(40)))
    assert results.count(None) == 5
    assert results.count(30) == 35
