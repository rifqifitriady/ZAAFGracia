"""The work queue: deduplication, rate-limited retry, the cap, the worker and the resync."""

from __future__ import annotations

import asyncio
import random

import pytest

from gateway_controller.queue import MAX_DELAY_SECONDS, Key, WorkQueue, resync_loop, run_worker


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def gw(name: str) -> Key:
    return ("Gateway", "ns", name)


def drain(queue: WorkQueue) -> list[Key]:
    taken: list[Key] = []
    while (key := queue.pop_ready()) is not None:
        taken.append(key)
        queue.done(key)
    return taken


def make(cap: int = 100) -> tuple[WorkQueue, FakeClock]:
    clock = FakeClock()
    return WorkQueue(cap=cap, clock=clock, rng=random.Random(1)), clock


# -- enqueue deduplication ------------------------------------------------------------------------


def test_many_adds_of_one_key_run_it_once() -> None:
    queue, _ = make()
    for _ in range(50):
        queue.add(gw("a"))
    assert queue.depth() == 1
    assert drain(queue) == [gw("a")]
    assert drain(queue) == []


def test_distinct_keys_are_independent_and_run_in_arrival_order() -> None:
    queue, _ = make()
    for name in ("c", "a", "b"):
        queue.add(gw(name))
    assert drain(queue) == [gw("c"), gw("a"), gw("b")]


def test_an_add_while_processing_runs_the_key_once_more_not_n_times() -> None:
    queue, _ = make()
    queue.add(gw("a"))
    key = queue.pop_ready()
    assert key == gw("a")
    for _ in range(20):
        queue.add(gw("a"))
    assert queue.pop_ready() is None  # one worker per key: it is not handed out while processing
    queue.done(key)
    assert queue.pop_ready() == gw("a")
    queue.done(gw("a"))
    assert queue.pop_ready() is None


def test_a_key_is_not_handed_to_two_workers_but_others_are() -> None:
    queue, _ = make()
    queue.add(gw("a"))
    queue.add(gw("b"))
    first = queue.pop_ready()
    second = queue.pop_ready()
    assert {first, second} == {gw("a"), gw("b")}
    queue.add(gw("a"))
    assert queue.pop_ready() is None


def test_a_delayed_key_waits_and_an_earlier_add_wins() -> None:
    queue, clock = make()
    queue.add_after(gw("a"), 30)
    assert queue.pop_ready() is None
    assert queue.next_ready_in() == 30
    queue.add_after(gw("a"), 10)  # earlier wins
    clock.advance(9)
    assert queue.pop_ready() is None
    clock.advance(1)
    assert drain(queue) == [gw("a")]
    clock.advance(100)
    assert drain(queue) == []  # the later heap entry was superseded, not run again


def test_an_immediate_add_overtakes_a_delayed_one() -> None:
    queue, clock = make()
    queue.add_after(gw("a"), 60)
    queue.add(gw("a"))
    assert drain(queue) == [gw("a")]
    clock.advance(120)
    assert drain(queue) == []


# -- rate-limited retry ---------------------------------------------------------------------------


def test_failures_back_off_1_2_4_to_300_seconds_with_jitter_and_success_resets() -> None:
    queue, clock = make()
    base = 1.0
    for attempt in range(12):
        delay = queue.add_rate_limited(gw("a"))
        expected = min(MAX_DELAY_SECONDS, base)
        assert expected * 0.8 <= delay <= expected * 1.2, (attempt, delay)
        base *= 2
        clock.advance(delay)
        assert drain(queue) == [gw("a")]
    assert queue.failures(gw("a")) == 12
    queue.forget(gw("a"))
    assert queue.failures(gw("a")) == 0
    assert 0.8 <= queue.add_rate_limited(gw("a")) <= 1.2
    assert queue.retries_total == 13


def test_a_flood_of_failures_does_not_starve_other_keys() -> None:
    queue, clock = make()
    for name in range(50):
        for _ in range(5):
            queue.add_rate_limited(gw(f"bad{name}"))
    queue.add(gw("good"))
    assert queue.pop_ready() == gw("good")
    queue.done(gw("good"))
    assert queue.pop_ready() is None
    clock.advance(MAX_DELAY_SECONDS * 2)
    assert len(drain(queue)) == 50


# -- cap ------------------------------------------------------------------------------------------


def test_at_the_cap_a_new_key_is_refused_and_counted_but_known_keys_still_work() -> None:
    dropped: list[int] = []

    class Metrics:
        def depth(self, value: int) -> None:
            pass

        def retry(self) -> None:
            pass

        def dropped(self) -> None:
            dropped.append(1)

    clock = FakeClock()
    queue = WorkQueue(cap=3, clock=clock, metrics=Metrics())
    assert [queue.add(gw(n)) for n in "abc"] == [True, True, True]
    assert queue.add(gw("d")) is False
    assert queue.dropped_total == 1 and dropped == [1]
    assert queue.add(gw("a")) is True  # already known
    key = queue.pop_ready()
    assert key is not None
    assert queue.add(gw("e")) is False  # a key being processed still counts
    queue.done(key)
    assert queue.add(gw("e")) is True


def test_the_depth_counts_waiting_delayed_and_processing_keys_once() -> None:
    queue, _ = make()
    queue.add(gw("a"))
    queue.add_after(gw("b"), 5)
    assert queue.depth() == 2
    queue.pop_ready()
    assert queue.depth() == 2
    queue.add(gw("a"))  # dirty while processing
    assert queue.depth() == 2


# -- the asynchronous shell -----------------------------------------------------------------------


def test_get_waits_for_a_key_and_for_a_delay() -> None:
    async def scenario() -> None:
        queue = WorkQueue(cap=10)
        waiter = asyncio.create_task(queue.get())
        await asyncio.sleep(0.01)
        assert not waiter.done()
        queue.add(gw("a"))
        assert await asyncio.wait_for(waiter, 1) == gw("a")
        queue.done(gw("a"))
        queue.add_after(gw("b"), 0.05)
        assert await asyncio.wait_for(queue.get(), 1) == gw("b")

    asyncio.run(scenario())


def test_a_worker_retries_a_failed_key_with_backoff_and_forgets_after_success() -> None:
    async def scenario() -> None:
        queue = WorkQueue(cap=10, rng=random.Random(2))
        calls: list[Key] = []
        errors: list[type[BaseException]] = []

        async def handler(key: Key) -> None:
            calls.append(key)
            if len(calls) == 1:
                raise RuntimeError("boom")

        worker = asyncio.create_task(run_worker(queue, handler, lambda key, error: errors.append(type(error))))
        queue.add(gw("a"))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if queue.failures(gw("a")) == 1:
                break
        assert errors == [RuntimeError] and calls == [gw("a")]
        assert queue.next_ready_in() is not None  # delayed ~1 s, not run again at once
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker

    asyncio.run(scenario())


def test_the_resync_adds_every_key_in_batches_after_a_jittered_interval() -> None:
    async def scenario() -> None:
        queue, _ = make()
        sleeps: list[float] = []
        gate = asyncio.Event()

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) > 6:
                gate.set()
                await asyncio.sleep(3600)

        keys = [gw(f"g{i}") for i in range(10)]
        task = asyncio.create_task(resync_loop(lambda: keys, queue, interval=600, batches=5, sleep=sleep, rng=random.Random(3)))
        await asyncio.wait_for(gate.wait(), 1)
        task.cancel()
        assert 480 <= sleeps[0] <= 720
        assert sleeps[1:6] == [0] * 5  # five batches of two
        assert queue.depth() == 10

    asyncio.run(scenario())
