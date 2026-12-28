"""The keyed work queue (K1 design section 9.4).

One key is one unit of work: `("Gateway", namespace, name)`, `("GatewayClass", "", name)` or
`("Pod", namespace, name)`.

* A key that is already waiting is not added twice.
* A key that is being processed and is added again runs once more afterwards, once, however many
  times it was added meanwhile (the dirty flag).
* A key is never handed to two workers at the same time.
* A failed key goes back with a per-key delay of 1 s doubling to 300 s, with +-20 % jitter; success
  forgets the failures.
* At the cap, a new unique key is refused and counted; the periodic resync adds it again later.

`WorkQueue` is synchronous and takes its clock and random source as arguments, so its timing is tested
with a fake clock. `get()` is the asynchronous shell around `pop_ready()`.
"""

from __future__ import annotations

import asyncio
import heapq
import random
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Protocol

Key = tuple[str, str, str]

BASE_DELAY_SECONDS = 1.0
MAX_DELAY_SECONDS = 300.0
JITTER = 0.2


class QueueMetrics(Protocol):
    def depth(self, value: int) -> None: ...
    def retry(self) -> None: ...
    def dropped(self) -> None: ...


class NoMetrics:
    def depth(self, value: int) -> None:
        pass

    def retry(self) -> None:
        pass

    def dropped(self) -> None:
        pass


class WorkQueue:
    def __init__(
        self,
        *,
        cap: int,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        metrics: QueueMetrics | None = None,
    ) -> None:
        self.cap = cap
        self.clock = clock
        self.rng = rng or random.Random()
        self.metrics: QueueMetrics = metrics or NoMetrics()
        self._ready: OrderedDict[Key, None] = OrderedDict()
        self._delayed: list[tuple[float, int, Key]] = []
        self._due: dict[Key, float] = {}  # key -> the ready time of its live heap entry
        self._processing: set[Key] = set()
        self._dirty: set[Key] = set()
        self._failures: dict[Key, int] = {}
        self._seq = 0
        self._wake = asyncio.Event()
        self.retries_total = 0
        self.dropped_total = 0

    # -- state -----------------------------------------------------------------------------------

    def known(self) -> int:
        """Unique keys in any state."""
        return len(self._ready) + len(self._due) + len(self._processing - self._ready.keys() - self._due.keys())

    def depth(self) -> int:
        return self.known()

    def failures(self, key: Key) -> int:
        return self._failures.get(key, 0)

    def clear(self) -> None:
        """Drops every waiting, delayed and failed key and the dirty marks. A key a worker is still
        processing stays until its `done()`, which then has nothing to re-add."""
        self._ready.clear()
        self._delayed.clear()
        self._due.clear()
        self._dirty.clear()
        self._failures.clear()
        self._publish()

    # -- adding ----------------------------------------------------------------------------------

    def add(self, key: Key) -> bool:
        """Runs `key` as soon as a worker is free. False when the cap refused a new key."""
        return self._add(key, 0.0)

    def add_after(self, key: Key, delay: float) -> bool:
        return self._add(key, max(0.0, delay))

    def add_rate_limited(self, key: Key) -> float:
        """Records a failure and re-adds `key` after its backoff. Returns the delay used."""
        failures = self._failures.get(key, 0)
        self._failures[key] = failures + 1
        base = min(MAX_DELAY_SECONDS, BASE_DELAY_SECONDS * (2**failures))
        delay = base * (1 + self.rng.uniform(-JITTER, JITTER))
        self.retries_total += 1
        self.metrics.retry()
        self._add(key, delay)
        return delay

    def forget(self, key: Key) -> None:
        self._failures.pop(key, None)

    def _add(self, key: Key, delay: float) -> bool:
        if key in self._processing and delay <= 0:
            self._dirty.add(key)
            self._publish()
            return True
        new = key not in self._ready and key not in self._due and key not in self._processing
        if new and self.known() >= self.cap:
            self.dropped_total += 1
            self.metrics.dropped()
            return False
        if delay <= 0:
            self._due.pop(key, None)  # a heap entry left behind is skipped when it comes up
            self._ready[key] = None
        elif key not in self._ready:
            ready_at = self.clock() + delay
            current = self._due.get(key)
            if current is None or ready_at < current:
                self._due[key] = ready_at
                self._seq += 1
                heapq.heappush(self._delayed, (ready_at, self._seq, key))
        self._publish()
        self._wake.set()
        return True

    # -- taking ----------------------------------------------------------------------------------

    def pop_ready(self) -> Key | None:
        """The oldest key that is ready and not being processed, or None."""
        now = self.clock()
        while self._delayed and self._delayed[0][0] <= now:
            ready_at, _, key = heapq.heappop(self._delayed)
            if self._due.get(key) != ready_at:
                continue  # superseded by an earlier add
            del self._due[key]
            self._ready[key] = None
        for key in self._ready:
            if key not in self._processing:
                del self._ready[key]
                self._processing.add(key)
                self._publish()
                return key
        return None

    def next_ready_in(self) -> float | None:
        """Seconds until a delayed key is ready; None when nothing is delayed."""
        while self._delayed and self._due.get(self._delayed[0][2]) != self._delayed[0][0]:
            heapq.heappop(self._delayed)
        if not self._delayed:
            return None
        return max(0.0, self._delayed[0][0] - self.clock())

    def done(self, key: Key) -> None:
        self._processing.discard(key)
        if key in self._dirty:
            self._dirty.discard(key)
            self._ready[key] = None
            self._wake.set()
        self._publish()

    async def get(self) -> Key:
        while True:
            key = self.pop_ready()
            if key is not None:
                return key
            self._wake.clear()
            wait = self.next_ready_in()
            try:
                await asyncio.wait_for(self._wake.wait(), wait)
            except TimeoutError:
                pass

    def _publish(self) -> None:
        self.metrics.depth(self.depth())


Handler = Callable[[Key], Awaitable[None]]


async def run_worker(queue: WorkQueue, handler: Handler, on_error: Callable[[Key, BaseException], None]) -> None:
    """Takes keys until cancelled. An exception from the handler re-adds the key with its backoff;
    success forgets its failures. `asyncio.CancelledError` is never swallowed."""
    while True:
        key = await queue.get()
        failed = False
        try:
            await handler(key)
        except Exception as error:  # noqa: BLE001 - a failed reconcile is retried, not fatal
            failed = True
            on_error(key, error)
        finally:
            queue.done(key)
        if failed:
            queue.add_rate_limited(key)
        else:
            queue.forget(key)


async def resync_loop(
    keys: Callable[[], list[Key]],
    queue: WorkQueue,
    *,
    interval: float,
    batches: int = 10,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rng: random.Random | None = None,
) -> None:
    """Every `interval` seconds, jittered by +-20 %, adds every key from `keys()`. The keys go in
    `batches` pieces with a yield to the event loop between them, so one resync never holds the loop
    for the whole key set; the batches are fairness yields, not a spread of the load over time (the
    queue's own workers pace the work)."""
    rng = rng or random.Random()
    while True:
        await sleep(interval * (1 + rng.uniform(-JITTER, JITTER)))
        everything = keys()
        size = max(1, -(-len(everything) // batches))
        for start in range(0, len(everything), size):
            for key in everything[start : start + size]:
                queue.add(key)
            await sleep(0)
