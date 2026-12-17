from __future__ import annotations

import pytest
from conftest import FakeClock

from zaaf_console_managed import ratelimit
from zaaf_console_managed.ratelimit import ClientRateLimit, client_key


def limiter(clock: FakeClock, *, burst: int = 3, per_second: float = 0.5, max_clients: int = 100) -> ClientRateLimit:
    return ClientRateLimit(burst=burst, per_second=per_second, clock=clock, max_clients=max_clients)


def test_the_named_numbers_are_the_ones_the_docs_state() -> None:
    # README and spec say 20 sign-in starts in a burst and 30 a minute; the reasoning is in the module docstring.
    assert ratelimit.LOGIN_BURST == 20
    assert ratelimit.LOGIN_REFILL_PER_SECOND == 0.5
    assert ratelimit.MAX_TRACKED_CLIENTS == 4096
    # One address can start at most 20 + 0.5 * 600 = 320 logins in the 10 minutes a pending login lives:
    # far below the 1000-entry store, so a single address can never evict genuine pending logins.
    assert ratelimit.LOGIN_BURST + ratelimit.LOGIN_REFILL_PER_SECOND * 600 < 1000


def test_a_burst_is_served_then_refused_with_the_time_until_the_next_token(clock: FakeClock) -> None:
    bucket = limiter(clock)
    assert [bucket.take("a") for _ in range(3)] == [0.0, 0.0, 0.0]
    assert bucket.take("a") == pytest.approx(2.0)  # one token at 0.5 a second
    clock.advance(0.5)
    assert bucket.take("a") == pytest.approx(1.5)  # a refused call takes nothing and the answer shrinks as time passes


def test_tokens_return_with_the_clock_and_never_pile_up_beyond_the_burst(clock: FakeClock) -> None:
    bucket = limiter(clock)
    for _ in range(3):
        bucket.take("a")
    clock.advance(2.0)
    assert bucket.take("a") == 0.0 and bucket.take("a") > 0.0  # one token came back in two seconds, not two
    clock.advance(3600)
    assert [bucket.take("a") for _ in range(3)] == [0.0, 0.0, 0.0] and bucket.take("a") > 0.0  # an hour idle is still a burst of 3


def test_a_partial_second_is_kept_not_rounded(clock: FakeClock) -> None:
    bucket = limiter(clock)
    for _ in range(3):
        bucket.take("a")
    clock.advance(1.0)
    assert bucket.take("a") == pytest.approx(1.0)  # half a token so far
    clock.advance(1.0)
    assert bucket.take("a") == 0.0


def test_clients_have_their_own_buckets(clock: FakeClock) -> None:
    bucket = limiter(clock)
    for _ in range(3):
        bucket.take("a")
    assert bucket.take("a") > 0.0
    assert bucket.take("b") == 0.0


def test_a_clock_that_steps_back_neither_refunds_nor_breaks_the_bucket(clock: FakeClock) -> None:
    bucket = limiter(clock)
    for _ in range(3):
        bucket.take("a")
    clock.advance(-1000)
    assert bucket.take("a") == pytest.approx(2.0)
    clock.advance(2.0)
    assert bucket.take("a") == 0.0


def test_the_table_of_clients_is_bounded_and_the_oldest_is_dropped(clock: FakeClock) -> None:
    bucket = limiter(clock, max_clients=3)
    for name in ("a", "b", "c"):
        bucket.take(name)
    assert len(bucket) == 3
    bucket.take("d")
    assert len(bucket) == 3
    # "a" was the least recently used; its bucket is gone, so it starts again with a full burst.
    for _ in range(3):
        bucket.take("a")
    assert bucket.take("a") > 0.0
    # Using "c" again keeps it: the next newcomer drops the least recently used one instead.
    bucket = limiter(clock, max_clients=2)
    bucket.take("x")
    bucket.take("y")
    bucket.take("x")
    bucket.take("z")
    assert set(bucket._buckets) == {"x", "z"}  # noqa: SLF001


@pytest.mark.parametrize(("peer", "key"), [
    ("203.0.113.7", "203.0.113.7"),
    ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
    ("2001:db8:1:2:ffff::1", "2001:db8:1:2::/64"),  # a whole /64 is one subscriber: it must not be a way to get fresh buckets
    ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
    ("::ffff:203.0.113.7", "203.0.113.7"),  # an IPv4 client of a dual-stack listener
    ("::1", "::/64"),
    ("testclient", "testclient"),
    ("", "unknown"),
    (None, "unknown"),
])
def test_a_client_is_its_ipv4_address_or_its_ipv6_64_prefix(peer: str | None, key: str) -> None:
    assert client_key(peer) == key


def _is_still_limited_after(clock: FakeClock, others: int) -> bool:
    """A default limiter: drain one client, let `others` other addresses in, ask for the drained one again."""
    bucket = ClientRateLimit(clock=clock)
    for _ in range(20):
        assert bucket.take("drained") == 0.0
    for n in range(others):
        bucket.take(f"other-{n}")
    return bucket.take("drained") > 0.0


def test_the_default_table_remembers_4096_addresses_and_forgets_the_4097th_by_behaviour(clock: FakeClock) -> None:
    assert _is_still_limited_after(clock, 4095)  # 4096 addresses in the table: the drained one is still in it
    assert not _is_still_limited_after(clock, 4096)  # the 4097th pushes the least recently used out: a fresh bucket


def test_the_default_burst_is_exactly_twenty_starts(clock: FakeClock) -> None:
    bucket = ClientRateLimit(clock=clock)
    assert [bucket.take("a") for _ in range(20)] == [0.0] * 20
    assert bucket.take("a") == pytest.approx(2.0)  # the 21st waits for the next token, at 0.5 a second
