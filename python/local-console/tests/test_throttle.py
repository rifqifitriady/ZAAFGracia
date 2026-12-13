from __future__ import annotations

from conftest import FakeClock

from zaaf_console.throttle import LoginThrottle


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
