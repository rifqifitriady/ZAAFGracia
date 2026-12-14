"""The async PostgreSQL pool (spec §2): min 2, max 10 connections, 5 s wait, autocommit connections.

Every unit of work opens an explicit `conn.transaction()`. A pool wait past 5 s or a lost connection
becomes 503 `database_unavailable`. The DSN is never logged or put in an error.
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

Connection = psycopg.AsyncConnection[dict[str, Any]]


class DatabaseUnavailable(Exception):
    """The database could not be reached within the startup deadline."""


def utc_iso(value: datetime) -> str:
    """Database timestamps in the API: UTC, ISO 8601 with a Z suffix."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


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
        except (PoolTimeout, psycopg.OperationalError) as error:
            raise Problem(503, "database_unavailable", "The database is unavailable.") from error

    async def ping(self) -> bool:
        try:
            async with self._pool.connection(timeout=2.0) as conn:
                await conn.execute("SELECT 1")
            return True
        except (PoolTimeout, psycopg.Error):
            return False
