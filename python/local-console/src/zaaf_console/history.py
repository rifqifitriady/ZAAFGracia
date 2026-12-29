"""Hourly traffic history for the weekday x hour chart: request counts per route in a private SQLite file.

Only route ids and counts are stored: no addresses, User-Agents, paths or hosts. The file is
`STATE_DIR/traffic-history.sqlite`, mode 0600, standard library `sqlite3` only.

    hourly(hour_utc INTEGER, route TEXT, requests INTEGER, r4xx INTEGER, r5xx INTEGER, covered_s INTEGER,
           PRIMARY KEY(hour_utc, route))

`hour_utc` is the hour start in epoch seconds. Coverage is per hour, not per route: it is stored on the row with
the reserved route `""`, which also holds the hour's total requests, so an hour that was observed but had no
traffic still exists. Route rows carry `covered_s` 0. At most 1,000 route ids are kept per hour; later ids fold
into the reserved id `"(other)"`, so the total stays exact.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zaaf_console.metrics_text import MetricsFormatError, parse
from zaaf_console.traffic import REQUESTS, TrafficUnavailable, fetch_metrics, increase, loopback_target

_log = logging.getLogger(__name__)

FILE_NAME = "traffic-history.sqlite"
FILE_MODE = 0o600
TOTAL_ROUTE = ""
OTHER_ROUTE = "(other)"
MAX_ROUTES_PER_HOUR = 1000
RETENTION_DAYS = 36
WINDOW_DAYS = 35
HOUR_SECONDS = 3600
INTERVAL_SECONDS = 60.0
# Two scrapes further apart than this have a missed scrape between them: a gap, not a rate (nothing is interpolated).
MAX_GAP_SECONDS = 150.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hourly (
    hour_utc  INTEGER NOT NULL,
    route     TEXT    NOT NULL,
    requests  INTEGER NOT NULL,
    r4xx      INTEGER NOT NULL,
    r5xx      INTEGER NOT NULL,
    covered_s INTEGER NOT NULL,
    PRIMARY KEY (hour_utc, route)
)
"""
_UPSERT = """
INSERT INTO hourly (hour_utc, route, requests, r4xx, r5xx, covered_s) VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT (hour_utc, route) DO UPDATE SET
    requests  = requests  + excluded.requests,
    r4xx      = r4xx      + excluded.r4xx,
    r5xx      = r5xx      + excluded.r5xx,
    covered_s = covered_s + excluded.covered_s
"""


class HistoryUnavailable(Exception):
    """The history file cannot be opened, read or written."""


@dataclass(frozen=True)
class Increase:
    requests: int
    r4xx: int
    r5xx: int


@dataclass(frozen=True)
class HourRow:
    hour_utc: int
    requests: int
    r4xx: int
    r5xx: int
    covered_s: int


class HistoryStore:
    """One connection per call, so the store can be used from any worker thread."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @contextlib.contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            # 0600 before SQLite opens the file: its journal then gets the same mode.
            fd = os.open(self._path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), FILE_MODE)
            try:
                os.fchmod(fd, FILE_MODE)
            finally:
                os.close(fd)
            db = sqlite3.connect(self._path, timeout=5.0)
            try:
                db.execute(_SCHEMA)
                yield db
            finally:
                db.close()
        except (sqlite3.Error, OSError, OverflowError, UnicodeError) as error:
            raise HistoryUnavailable(type(error).__name__) from error

    def add(self, hour_utc: int, increases: Mapping[str, Increase], covered_s: int) -> None:
        """Adds one counted interval to `hour_utc`: its length to the coverage and its increases to the routes."""
        with self._connection() as db, db:  # `with db` is one transaction
            db.execute("BEGIN IMMEDIATE")  # the cap check and the writes share this write transaction
            known = {
                route
                for (route,) in db.execute(
                    "SELECT route FROM hourly WHERE hour_utc = ? AND route NOT IN (?, ?)", (hour_utc, TOTAL_ROUTE, OTHER_ROUTE)
                )
            }
            own: dict[str, Increase] = {}
            other = [0, 0, 0]
            total = [0, 0, 0]
            # Busiest first, ties by id, so which ids keep a row does not depend on dict order.
            for route, inc in sorted(increases.items(), key=lambda item: (-item[1].requests, item[0])):
                if inc.requests == 0 and inc.r4xx == 0 and inc.r5xx == 0:
                    continue
                total[0] += inc.requests
                total[1] += inc.r4xx
                total[2] += inc.r5xx
                reserved = route in (TOTAL_ROUTE, OTHER_ROUTE)
                if not reserved and (route in known or len(known) < MAX_ROUTES_PER_HOUR):
                    known.add(route)
                    own[route] = inc
                else:
                    other[0] += inc.requests
                    other[1] += inc.r4xx
                    other[2] += inc.r5xx
            db.execute(_UPSERT, (hour_utc, TOTAL_ROUTE, *total, covered_s))
            for route, inc in own.items():
                db.execute(_UPSERT, (hour_utc, route, inc.requests, inc.r4xx, inc.r5xx, 0))
            if any(other):
                db.execute(_UPSERT, (hour_utc, OTHER_ROUTE, *other, 0))

    def prune(self, older_than_hour: int) -> None:
        """Deletes every row of an hour that starts before `older_than_hour`."""
        with self._connection() as db, db:
            db.execute("DELETE FROM hourly WHERE hour_utc < ?", (older_than_hour,))

    def read(self, since_hour: int, route: str) -> list[HourRow]:
        """The covered hours from `since_hour` on, ascending. `route` "" is every route together; a route
        without traffic in a covered hour reads as zero requests, not as a missing hour."""
        query = """
            SELECT t.hour_utc, COALESCE(r.requests, 0), COALESCE(r.r4xx, 0), COALESCE(r.r5xx, 0), t.covered_s
            FROM hourly AS t
            LEFT JOIN hourly AS r ON r.hour_utc = t.hour_utc AND r.route = ?
            WHERE t.route = ? AND t.hour_utc >= ? AND t.covered_s > 0
            ORDER BY t.hour_utc
        """
        with self._connection() as db:
            return [HourRow(*row) for row in db.execute(query, (route, TOTAL_ROUTE, since_hour))]

    def routes(self, since_hour: int) -> list[str]:
        """Every route id seen from `since_hour` on (the fold id included), sorted."""
        with self._connection() as db:
            rows = db.execute(
                "SELECT DISTINCT route FROM hourly WHERE hour_utc >= ? AND route <> ? ORDER BY route", (since_hour, TOTAL_ROUTE)
            )
            return [route for (route,) in rows]


Series = tuple[str, str]  # (status_class, error), the labels one counter series is told apart by
Counts = Mapping[str, Mapping[Series, float]]  # route -> series -> cumulative count


def _counts(text: str) -> dict[str, dict[Series, float]]:
    """Parses one answer and keeps only `gatewayd_requests_total`, one cumulative value per route and series."""
    routes: dict[str, dict[Series, float]] = {}
    for (name, labels), value in parse(text).items():
        if name != REQUESTS or not math.isfinite(value):
            continue
        label = dict(labels)
        route, status = label.get("route"), label.get("status_class")
        if route is None or status is None:
            continue
        series = routes.setdefault(route, {})
        key = (status, label.get("error", ""))
        series[key] = series.get(key, 0.0) + value
    return routes


@dataclass(frozen=True)
class Interval:
    """What one counted stretch between two scrapes adds to the history."""

    hour_utc: int
    covered_s: int
    increases: dict[str, Increase]


class HistoryRecorder:
    """Scrapes gatewayd's `/metrics` every 60 s, whenever the console runs, and writes the increases per hour.

    It is independent of the on-demand 5 s `TrafficCollector` (which stops after 120 s without a look). It
    reads only `gatewayd_requests_total`, over the same loopback-only, bounded fetch."""

    def __init__(
        self,
        store: HistoryStore,
        address: Callable[[], str | None],
        *,
        fetch: Callable[[str, int], Awaitable[str]] = fetch_metrics,
        interval: float = INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        refresh: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        """`address` gives the metrics address or raises `TrafficUnavailable`; `refresh`, when given, runs
        before each scrape so that `address` is current (apply mode passes the runtime snapshot)."""
        self.store = store
        self._address = address
        self._fetch = fetch
        self._interval = interval
        self._clock = clock
        self._wall = wall
        self._refresh = refresh
        self._previous: tuple[float, Counts] | None = None
        self._target: tuple[str, int] | None = None
        self._scrape_reason: str | None = None
        self._write_failed = False
        self._logged_hours: dict[str, int] = {}
        self._pruned_hour: int | None = None
        self._task: asyncio.Task[None] | None = None

    def observe(self, counts: Counts, at: float, wall_s: float) -> Interval | None:
        """Pairs this scrape with the previous one. A gap (longer than 150 s, or a clock that did not move)
        counts nothing; a counter that dropped counts its new value, as `increase` does."""
        previous, self._previous = self._previous, (at, counts)
        if previous is None:
            return None
        before_at, before = previous
        elapsed = at - before_at
        if not 0 < elapsed <= MAX_GAP_SECONDS:
            return None
        increases: dict[str, Increase] = {}
        for route, series in counts.items():
            old = before.get(route, {})
            # Each series restarts on its own, so each one is compared with its own previous value.
            requests = r4xx = r5xx = 0.0
            for key, value in series.items():
                step = increase(old.get(key, 0.0), value)
                requests += step
                if key[0] == "4xx":
                    r4xx += step
                elif key[0] == "5xx":
                    r5xx += step
            if not (math.isfinite(requests) and math.isfinite(r4xx) and math.isfinite(r5xx)):
                raise MetricsFormatError("the counters are out of range")
            step = Increase(round(requests), round(r4xx), round(r5xx))
            if step.requests > 0:
                increases[route] = step
        return Interval(int(wall_s // HOUR_SECONDS) * HOUR_SECONDS, round(elapsed), increases)

    async def tick(self) -> None:
        """One scrape and its write. Scrape and store failures are remembered, never raised."""
        if self._refresh is not None:
            with contextlib.suppress(Exception):  # the address then answers from what it last knew
                await self._refresh()
        try:
            target = loopback_target(self._address())
        except TrafficUnavailable as error:
            self._scrape_reason, self._previous, self._target = error.reason, None, None
            return
        if target != self._target:
            self._target, self._previous = target, None  # a different endpoint is a different counter set
        try:
            text = await self._fetch(*target)
            at, wall_s = self._clock(), self._wall()
            counts = await asyncio.to_thread(_counts, text)
        except TrafficUnavailable as error:
            self._scrape_reason = error.reason
            return
        except OSError:
            self._scrape_reason = "metrics_unreachable"
            return
        except MetricsFormatError:
            self._scrape_reason = "metrics_invalid"
            return
        if self._target != target:  # the address changed while this answer was on its way
            return
        self._scrape_reason = None
        hour = int(wall_s // HOUR_SECONDS) * HOUR_SECONDS
        try:
            interval = self.observe(counts, at, wall_s)
        except (MetricsFormatError, ValueError, OverflowError) as error:
            self._scrape_reason = "metrics_invalid"
            self._log_once_per_hour(
                "scrape", hour, "The gateway counters could not be added up for the traffic history (%s); this minute is skipped.", error
            )
            return
        await self._write(interval, hour)

    async def _write(self, interval: Interval | None, hour: int) -> None:
        prune_before = None if self._pruned_hour == hour else hour - RETENTION_DAYS * 24 * HOUR_SECONDS
        if interval is None and prune_before is None:
            return
        try:
            await asyncio.to_thread(self._apply, interval, prune_before)
        except HistoryUnavailable as error:
            self._write_failed = True
            self._log_once_per_hour(
                "write", hour, "The traffic history could not be written (%s); it is tried again every minute.", error
            )
            return
        self._write_failed = False
        if prune_before is not None:
            self._pruned_hour = hour

    def _apply(self, interval: Interval | None, prune_before: int | None) -> None:
        if interval is not None:
            self.store.add(interval.hour_utc, interval.increases, interval.covered_s)
        if prune_before is not None:
            self.store.prune(prune_before)

    def _log_once_per_hour(self, kind: str, hour: int, message: str, *args: object) -> None:
        """Logs `message` at most once per UTC hour for each kind of problem, so they do not hide one another."""
        if self._logged_hours.get(kind) == hour:
            return
        self._logged_hours[kind] = hour
        _log.warning(message, *args)

    def start(self) -> None:
        """Starts the 60 s loop (the first scrape at once). Needs a running event loop."""
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - the recorder must outlive any one bad minute
                self._log_once_per_hour(
                    "unexpected",
                    int(self._wall() // HOUR_SECONDS) * HOUR_SECONDS,
                    "The traffic history recorder hit an unexpected error (%s); it is tried again every minute.",
                    type(error).__name__,
                )
            await asyncio.sleep(self._interval)

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        # The task's own cancellation comes back as a result; a cancellation of the caller still raises here.
        await asyncio.gather(task, return_exceptions=True)

    async def answer(self, route: str | None) -> dict[str, Any]:
        """The body of `GET /api/runtime/traffic/history`."""
        now = self._wall()
        since = int(now // HOUR_SECONDS) * HOUR_SECONDS - WINDOW_DAYS * 24 * HOUR_SECONDS
        try:
            rows = await asyncio.to_thread(self.store.read, since, TOTAL_ROUTE if route is None else route)
            routes = await asyncio.to_thread(self.store.routes, since)
        except HistoryUnavailable:
            return {"available": False, "reason": "history_unavailable"}
        if self._write_failed:
            return {"available": False, "reason": "history_unavailable"}
        if not rows and self._scrape_reason is not None:
            return {"available": False, "reason": self._scrape_reason}
        return {
            "available": True,
            "days": WINDOW_DAYS,
            "now_ms": int(now * 1000),
            "hours": [
                {
                    "t_ms": row.hour_utc * 1000,
                    "requests": row.requests,
                    "r4xx": row.r4xx,
                    "r5xx": row.r5xx,
                    # An interval is credited whole to the later scrape's hour, so a sum can pass the hour.
                    "covered_s": min(row.covered_s, HOUR_SECONDS),
                }
                for row in rows
            ],
            "routes": routes,
        }
