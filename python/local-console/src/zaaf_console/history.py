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

import contextlib
import os
import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

FILE_NAME = "traffic-history.sqlite"
FILE_MODE = 0o600
TOTAL_ROUTE = ""
OTHER_ROUTE = "(other)"
MAX_ROUTES_PER_HOUR = 1000
RETENTION_DAYS = 36
WINDOW_DAYS = 35
HOUR_SECONDS = 3600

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
