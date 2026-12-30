"""The credential lane of one stream (spec 5.2): pure rules, no I/O, no clock of its own.

Per key set a stream has one lane. A lane holds what the node acknowledged (`held`), at most one unacknowledged
message (`in_flight`) and decides, from the newest generation the distributor knows (`Head`), what to send next:

* nothing while a message is unacknowledged, while a rejected generation is current, during the retry back-off of
  the current generation (a newer generation cancels it), or within 500 ms of the last write;
* a full set when the node holds nothing, another epoch, a generation newer than the database (a restore), more
  than `WINDOW_GENERATIONS` behind, or after a `CREDENTIAL_BASE_MISMATCH`;
* otherwise one coalesced delta from the held generation to the newest;
* a beacon when the node is current, at most every 10 s, and only when the database was consulted within the
  last 10 s (a distributor that cannot read the database proves nothing).

`on_result` applies the NACK table. The core's stream loop calls `credential_consumer.py`, which does the I/O.
The constants are module attributes read at use time, so tests can shorten them."""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass, field
from itertools import islice

SPACING_SECONDS = 0.5
BEACON_SECONDS = 10.0
RESULT_TIMEOUT_SECONDS = 120.0
RETRY_FIRST_SECONDS = 1.0
RETRY_MAX_SECONDS = 60.0
WINDOW_GENERATIONS = 500
FULL_SEND_LIMIT = 16
# Answers worth sending again with the back-off a snapshot has; every other code is final for the generation it answered.
TEMPORARY_CODES = frozenset({"RELOAD_BUSY", "NOT_READY", "CREDENTIALS_PENDING"})
RESYNC_CODES = frozenset({"CREDENTIAL_BASE_MISMATCH"})
NEVER = float("-inf")


@dataclass(frozen=True)
class Head:
    """The newest state of a key set the distributor read, and when (monotonic seconds)."""

    epoch: int
    generation: int
    checked_at: float


@dataclass(frozen=True)
class Pending:
    kind: str  # "full" or "delta"
    epoch: int
    generation: int
    sent_at: float


@dataclass(frozen=True)
class Outcome:
    """`kind`: acked, retry, resync, blocked, close or unexpected."""

    kind: str
    code: str | None = None


@dataclass
class Lane:
    key_set: str
    held: tuple[int, int] | None = None  # (epoch, generation) the node acknowledged or reported in its Hello
    in_flight: Pending | None = None
    last_write: float = NEVER
    last_beacon: float = NEVER
    retry_at: float = NEVER
    retry_delay: float | None = None
    retry_for: tuple[int, int] | None = None  # the generation a temporary NACK answered: the back-off holds only it
    blocked: tuple[int, int] | None = None  # the head a final NACK answered: nothing is sent for it
    resync: tuple[int, int] | None = None  # the head a full set is owed for
    last_error: str | None = None

    def plan(self, now: float, head: Head | None) -> str | None:
        """"full", "delta", "beacon" or None."""
        if head is None or self.in_flight is not None:
            return None
        key = (head.epoch, head.generation)
        if self.blocked == key or now < self._retry_at(key) or now - self.last_write < SPACING_SECONDS:
            return None
        if self.held is None or self.held[0] != head.epoch or self.held[1] > head.generation or self.resync == key:
            return "full"
        if self.held[1] == head.generation:
            fresh = now - head.checked_at < BEACON_SECONDS
            return "beacon" if fresh and now - self.last_beacon >= BEACON_SECONDS else None
        return "full" if head.generation - self.held[1] > WINDOW_GENERATIONS else "delta"

    def due(self, now: float, head: Head | None) -> float | None:
        """When this lane next needs a look (monotonic seconds); None when only a message from outside can change it."""
        if head is None or self.in_flight is not None:
            return None
        key = (head.epoch, head.generation)
        if self.blocked == key:
            return None
        at = max(self._retry_at(key), self.last_write + SPACING_SECONDS)
        if self.held == key and self.resync != key:
            return max(at, self.last_beacon + BEACON_SECONDS)
        return at

    def _retry_at(self, key: tuple[int, int]) -> float:
        """The end of the back-off for the head `key`: a newer generation is not held by the back-off of an older one."""
        return self.retry_at if self.retry_for == key else NEVER

    def sent(self, kind: str, epoch: int, generation: int, now: float) -> None:
        self.last_write = now
        if kind == "beacon":
            self.last_beacon = now
        else:
            self.in_flight = Pending(kind, epoch, generation, now)

    def expired(self, now: float) -> bool:
        return self.in_flight is not None and now - self.in_flight.sent_at >= RESULT_TIMEOUT_SECONDS

    def deadline(self) -> float | None:
        return None if self.in_flight is None else self.in_flight.sent_at + RESULT_TIMEOUT_SECONDS

    def on_result(self, epoch: int, generation: int, ack: bool, codes: list[str], now: float) -> Outcome:
        pending = self.in_flight
        if pending is None or (pending.epoch, pending.generation) != (epoch, generation):
            return Outcome("unexpected")
        self.in_flight = None
        key = (epoch, generation)
        if ack:
            self.held, self.blocked, self.resync, self.last_error = key, None, None, None
            self.retry_at, self.retry_delay, self.retry_for = NEVER, None, None
            return Outcome("acked")
        code = codes[0] if codes else "UNKNOWN"
        self.last_error = code
        if code in RESYNC_CODES or (code == "CREDENTIAL_SET_INVALID" and pending.kind == "delta"):
            if pending.kind == "delta":
                self.resync = key
                return Outcome("resync", code)
            self.blocked = key
            return Outcome("blocked", code)
        if code == "CREDENTIAL_SET_INVALID":
            self.blocked = key
            return Outcome("close", code)  # the node refuses a full set: this stream is no use, the node reconnects with its backoff
        if code in TEMPORARY_CODES:
            # The back-off doubles while the same generation is answered so; a newer one starts again at the first delay.
            delay = self.retry_delay if self.retry_delay is not None and self.retry_for == key else RETRY_FIRST_SECONDS
            self.retry_at, self.retry_delay, self.retry_for = now + delay, min(delay * 2, RETRY_MAX_SECONDS), key
            return Outcome("retry", code)
        self.blocked = key  # GENERATION_CONFLICT, EPOCH_STALE, CREDENTIAL_SET_TOO_LARGE and anything unknown
        return Outcome("blocked", code)


@dataclass
class Lanes:
    """The lanes of one stream: one per declared key set, only while the node lists `credential_sets`."""

    enabled: bool
    reported: dict[str, tuple[int, int]] = field(default_factory=dict)  # the node's Hello
    stream: int = 0  # a number the distributor gives the stream: its places at the gate are the stream's, not the node's
    lanes: dict[str, Lane] = field(default_factory=dict)
    needed: dict[str, tuple[int, int]] = field(default_factory=dict)  # (epoch, generation) each must reach

    def declare(self, key_sets: set[str], heads: dict[str, Head | None]) -> list[str]:
        """The key sets this stream is sent: those its newest or its node's desired snapshot declares. A lane of one
        neither declares any more is dropped (its id is returned). `needed` is the (epoch, generation) each must hold before a snapshot that declares it is
        sent: the newest the distributor knows when the first snapshot that declares it was declared (spec 5.2 step 6).
        Once the stream holds that, later snapshots do not wait for newer generations: the lane sends them, and the node
        answers `CREDENTIALS_PENDING` to a snapshot it cannot apply yet. Another epoch is a new start: it is needed again.

        A set the node reports in its Hello counts as held only when it can be a set of this database: the epoch is the
        database's and the generation is not past it. Anything else (a node that kept a set of another epoch, or from
        before a restore) is not a baseline to build on or to rely on, so the lane starts with nothing held and is sent
        a full set."""
        if not self.enabled:
            return []
        for key_set in key_sets:
            head = heads.get(key_set)
            if key_set not in self.lanes:
                held = self.reported.get(key_set)
                if held is not None and head is not None and (held[0] != head.epoch or held[1] > head.generation):
                    held = None
                self.lanes[key_set] = Lane(key_set, held=held)
            need = self.needed.get(key_set)
            if head is not None and (need is None or need[0] != head.epoch):
                self.needed[key_set] = (head.epoch, head.generation)
        dropped = [key_set for key_set in self.lanes if key_set not in key_sets]
        for key_set in dropped:
            del self.lanes[key_set]
            self.needed.pop(key_set, None)
        # The node lets go of a set its revisions no longer declare: what its Hello reported for a set not declared now
        # (a dropped lane, or one this stream never had) is not what it will hold, so a lane declared later starts from
        # nothing held and sends the full set. A node that kept the set acknowledges that set again.
        for key_set in [k for k in self.reported if k not in key_sets]:
            del self.reported[key_set]
        return dropped

    def ready(self, key_sets: set[str]) -> bool:
        """Every key set is acknowledged on this stream at its needed (epoch, generation) or a later one (a node that
        lists no `credential_sets` is never ready for one, and neither is a key set the database does not have).

        A later epoch counts: `needed` is set when a snapshot is declared, and a fence that raises the epoch afterwards
        reaches the head (and the lane) before it reaches `needed`, so a node that acknowledged the fenced set holds
        something newer than what was needed."""
        if not key_sets:
            return True
        if not self.enabled:
            return False
        for key_set in key_sets:
            lane, need = self.lanes.get(key_set), self.needed.get(key_set)
            if lane is None or lane.held is None or need is None or lane.held < need:
                return False
        return True

    def expired(self, now: float) -> bool:
        return any(lane.expired(now) for lane in self.lanes.values())

    def deadline(self) -> float | None:
        deadlines = [d for lane in self.lanes.values() if (d := lane.deadline()) is not None]
        return min(deadlines) if deadlines else None

    def next_due(self, now: float, heads: dict[str, Head | None]) -> float | None:
        dues = [d for lane in self.lanes.values() if (d := lane.due(now, heads.get(lane.key_set))) is not None]
        return min(dues) if dues else None


class FullGate:
    """At most `FULL_SEND_LIMIT` full sets are being written at once, distributor-wide, longest waiting first.
    A ticket is `(owner, key set)`, the owner being one stream (a node's newer stream has its own). The queue is an
    insertion-ordered dict used as an ordered set, so asking, leaving and looking are constant time however many streams
    wait."""

    def __init__(self) -> None:
        self.holding: set[tuple[Hashable, str]] = set()
        self.queue: dict[tuple[Hashable, str], None] = {}

    def acquire(self, ticket: tuple[Hashable, str]) -> bool:
        if ticket in self.holding:
            return True
        self.queue.setdefault(ticket, None)
        free = FULL_SEND_LIMIT - len(self.holding)
        if free > 0 and ticket in islice(self.queue, free):
            del self.queue[ticket]
            self.holding.add(ticket)
            return True
        return False

    def withdraw(self, ticket: tuple[Hashable, str]) -> None:
        """Leaves the line (a lane that no longer asks for a full set); a place being written with is kept."""
        self.queue.pop(ticket, None)

    def release(self, ticket: tuple[Hashable, str]) -> None:
        self.holding.discard(ticket)
        self.queue.pop(ticket, None)

    def release_all(self, owner: Hashable) -> None:
        for ticket in [t for t in (*self.holding, *self.queue) if t[0] == owner]:
            self.release(ticket)
