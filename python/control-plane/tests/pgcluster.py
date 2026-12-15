"""PostgreSQL 17 for tests: `GATEWAY_CONTROL_TEST_DSN` (CI), else a throwaway `initdb` cluster on a
private Unix socket (no TCP port). Used by `tests/conftest.py` and, since C2, by the end-to-end
harness `tests/integration/control_plane.py`. A missing or non-17 server fails, never skips."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo


@dataclass(frozen=True)
class PgServer:
    admin_dsn: str
    started_here: bool = False  # True for the throwaway cluster started by `postgres_17` (Unix socket only)

    def dsn(self, dbname: str) -> str:
        return make_conninfo(self.admin_dsn, dbname=dbname)

    def admin(self) -> psycopg.Connection:
        return psycopg.connect(self.admin_dsn, autocommit=True, connect_timeout=10)


def require_17(server: PgServer) -> None:
    with server.admin() as conn:
        row = conn.execute("SHOW server_version_num").fetchone()
    assert row is not None
    if int(row[0]) // 10000 != 17:
        pytest.fail(f"PostgreSQL 17 is required; the test server reports server_version_num {row[0]}", pytrace=False)


def pg_bin() -> Path | None:
    if os.environ.get("PG_BIN"):
        return Path(os.environ["PG_BIN"])
    found = shutil.which("initdb")
    return Path(found).parent if found else None


@contextlib.contextmanager
def postgres_17() -> Iterator[PgServer]:
    dsn = os.environ.get("GATEWAY_CONTROL_TEST_DSN")
    if dsn:
        server = PgServer(dsn)
        require_17(server)
        yield server
        return
    bin_dir = pg_bin()
    if bin_dir is None or not (bin_dir / "initdb").is_file():
        pytest.fail(
            "PostgreSQL 17 not found. Install it (macOS: `brew install postgresql@17`, then "
            '`export PG_BIN="$(brew --prefix postgresql@17)/bin"`) or set GATEWAY_CONTROL_TEST_DSN.',
            pytrace=False,
        )
    # Unix socket paths are limited to about 104 bytes on macOS: keep the directory short.
    root = Path(tempfile.mkdtemp(prefix="gcpg-", dir="/tmp"))
    data, sockets = root / "data", root / "sock"
    sockets.mkdir(mode=0o700)
    try:
        subprocess.run(
            [bin_dir / "initdb", "-D", data, "-U", "postgres", "--auth=trust", "-E", "UTF8", "--no-locale"],
            check=True, capture_output=True, timeout=120,
        )
        subprocess.run(
            [bin_dir / "pg_ctl", "-D", data, "-l", root / "server.log", "-w", "-t", "60",
             "-o", f"-c listen_addresses='' -c unix_socket_directories={sockets} -c fsync=off", "start"],
            check=True, capture_output=True, timeout=90,
        )
        server = PgServer(f"host={sockets} port=5432 user=postgres dbname=postgres", started_here=True)
        require_17(server)
        yield server
    finally:
        subprocess.run([bin_dir / "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"], capture_output=True, timeout=60)
        shutil.rmtree(root, ignore_errors=True)


def create_database(server: PgServer, template: str) -> str:
    name = "gc_" + uuid.uuid4().hex[:16]
    with server.admin() as conn:
        conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(name), sql.Identifier(template)))
    return name


def drop_database(server: PgServer, name: str) -> None:
    with server.admin() as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
