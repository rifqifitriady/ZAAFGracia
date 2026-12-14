"""The async PostgreSQL pool (spec §2): min 2, max 10 connections, 5 s wait, autocommit connections.

Every unit of work opens an explicit `conn.transaction()`. Every pool connection bounds lock waits
(`lock_timeout`, 5 s as for the publish set lock) and statements (`statement_timeout`, 10 s), so no
request waits forever (spec §7). A pool wait past 5 s or a lost connection becomes 503
`database_unavailable`; a lock wait past the lock timeout or a statement past the statement timeout
503 `database_timeout` (`Retry-After: 1`). `set_busy` is only the publish set-lock timeout, which
the publish handler maps itself before the error reaches here. The DSN is never logged or put in an
error.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from gateway_control.problems import Problem

POOL_MIN = 2
POOL_MAX = 10
POOL_WAIT_SECONDS = 5.0
OPEN_TIMEOUT_SECONDS = 10.0
# Session defaults of every pool connection, read when the connection is made. Publish also sets
# them with SET LOCAL (spec §7).
LOCK_TIMEOUT = "5s"
STATEMENT_TIMEOUT = "10s"

Connection = psycopg.AsyncConnection[dict[str, Any]]


class DatabaseUnavailable(Exception):
    """The database could not be reached within the startup deadline."""


def utc_iso(value: datetime) -> str:
    """Database timestamps in the API: UTC, ISO 8601 with a Z suffix."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


async def _bound_waits(conn: Connection) -> None:
    await conn.execute(
        "SELECT set_config('lock_timeout', %s, false), set_config('statement_timeout', %s, false)",
        (LOCK_TIMEOUT, STATEMENT_TIMEOUT),
    )


class Database:
    def __init__(self, dsn: str, *, min_size: int = POOL_MIN, max_size: int = POOL_MAX, wait_timeout: float = POOL_WAIT_SECONDS) -> None:
        self._pool: AsyncConnectionPool[Connection] = AsyncConnectionPool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            timeout=wait_timeout,
            open=False,
            kwargs={"autocommit": True, "row_factory": dict_row},
            check=AsyncConnectionPool.check_connection,
            configure=_bound_waits,
            name="gateway-control",
        )

    async def open(self, timeout: float = OPEN_TIMEOUT_SECONDS) -> None:
        try:
            await self._pool.open(wait=True, timeout=timeout)
        except PoolTimeout as error:
            await self._pool.close()
            raise DatabaseUnavailable() from error

    async def close(self) -> None:
        await self._pool.close()

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[Connection]:
        try:
            async with self._pool.connection() as conn:
                yield conn
        # Both are OperationalErrors too, so they come first. A lock timeout here is any lock wait
        # but the publish set lock (that one is `set_busy`, mapped in publish.py).
        except (psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled) as error:
            raise Problem(503, "database_timeout", "The database did not answer in time.", headers={"Retry-After": "1"}) from error
        except (PoolTimeout, psycopg.OperationalError) as error:
            raise Problem(503, "database_unavailable", "The database is unavailable.") from error

    async def ping(self) -> bool:
        try:
            async with self._pool.connection(timeout=2.0) as conn:
                await conn.execute("SELECT 1")
            return True
        except (PoolTimeout, psycopg.Error):
            return False
