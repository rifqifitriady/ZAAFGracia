from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import pytest
from oidc_issuer import AUDIENCE, FakeIssuer, SigningKey
from pki import TestCa
from psycopg import sql
from psycopg.conninfo import make_conninfo

from gateway_control.settings import OidcSettings
from gateway_control.store.migrate import load_migrations, migrate

REPO_ROOT = Path(__file__).resolve().parents[3]
EXAMPLE_CONFIG = REPO_ROOT / "examples" / "standalone" / "gateway.json"


# --- gatewayd ------------------------------------------------------------------------------------


@pytest.fixture
def gatewayd_bin() -> Path:
    """The real gatewayd release binary: $ZAAF_GATEWAYD or target/release/gatewayd."""
    path = Path(os.environ.get("ZAAF_GATEWAYD", REPO_ROOT / "target" / "release" / "gatewayd"))
    if not path.is_file():
        pytest.fail(f"gatewayd not found at {path}; run `cargo build --release --locked -p gatewayd` or set ZAAF_GATEWAYD", pytrace=False)
    return path


@pytest.fixture
def fake_gatewayd(tmp_path: Path) -> Callable[[str], Path]:
    """Writes an executable Python script that stands in for gatewayd. `--version` prints
    "gatewayd fake"; anything else runs `body`."""

    def make(body: str) -> Path:
        script = tmp_path / f"fake-gatewayd-{len(list(tmp_path.glob('fake-gatewayd-*')))}"
        script.write_text(
            f"#!{sys.executable}\nimport json, os, sys, time\n"
            "if sys.argv[1:] == ['--version']:\n    print('gatewayd fake')\n    sys.exit(0)\n"
            f"{body}\n"
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    return make


# --- PostgreSQL 17 -------------------------------------------------------------------------------


@dataclass(frozen=True)
class PgServer:
    admin_dsn: str

    def dsn(self, dbname: str) -> str:
        return make_conninfo(self.admin_dsn, dbname=dbname)

    def admin(self) -> psycopg.Connection:
        return psycopg.connect(self.admin_dsn, autocommit=True, connect_timeout=10)


def _require_17(server: PgServer) -> None:
    with server.admin() as conn:
        row = conn.execute("SHOW server_version_num").fetchone()
    assert row is not None
    if int(row[0]) // 10000 != 17:
        pytest.fail(f"PostgreSQL 17 is required; the test server reports server_version_num {row[0]}", pytrace=False)


def _pg_bin() -> Path | None:
    if os.environ.get("PG_BIN"):
        return Path(os.environ["PG_BIN"])
    found = shutil.which("initdb")
    return Path(found).parent if found else None


@pytest.fixture(scope="session")
def pg() -> Iterator[PgServer]:
    """GATEWAY_CONTROL_TEST_DSN (CI), else a throwaway cluster from initdb on a private Unix socket."""
    dsn = os.environ.get("GATEWAY_CONTROL_TEST_DSN")
    if dsn:
        server = PgServer(dsn)
        _require_17(server)
        yield server
        return
    bin_dir = _pg_bin()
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
        server = PgServer(f"host={sockets} port=5432 user=postgres dbname=postgres")
        _require_17(server)
        yield server
    finally:
        subprocess.run([bin_dir / "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"], capture_output=True, timeout=60)
        shutil.rmtree(root, ignore_errors=True)


def _create_db(server: PgServer, template: str) -> str:
    name = "gc_" + uuid.uuid4().hex[:16]
    with server.admin() as conn:
        conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(name), sql.Identifier(template)))
    return name


def _drop_db(server: PgServer, name: str) -> None:
    with server.admin() as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture(scope="session")
def migrated_template(pg: PgServer) -> Iterator[str]:
    """A database with every migration applied; each test clones it."""
    name = _create_db(pg, "template0")
    with psycopg.connect(pg.dsn(name), autocommit=True) as conn:
        migrate(conn, load_migrations())
    yield name
    _drop_db(pg, name)


@pytest.fixture
def database(pg: PgServer, migrated_template: str) -> Iterator[str]:
    """DSN of a fresh, migrated database."""
    name = _create_db(pg, migrated_template)
    yield pg.dsn(name)
    _drop_db(pg, name)


@pytest.fixture
def empty_database(pg: PgServer) -> Iterator[str]:
    """DSN of a fresh database with no schema at all."""
    name = _create_db(pg, "template0")
    yield pg.dsn(name)
    _drop_db(pg, name)


# --- fake OIDC issuer ----------------------------------------------------------------------------

class FakeClock:
    """Monotonic clock for the key cache; starts at 1000 s."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(scope="session")
def test_ca(tmp_path_factory: pytest.TempPathFactory) -> TestCa:
    return TestCa(tmp_path_factory.mktemp("pki"))


@pytest.fixture(scope="session")
def rsa_key() -> SigningKey:
    return SigningKey("rsa-1", "RS256")


@pytest.fixture(scope="session")
def ec_key() -> SigningKey:
    return SigningKey("ec-1", "ES256")


@pytest.fixture
def issuer(test_ca: TestCa, rsa_key: SigningKey, ec_key: SigningKey) -> Iterator[FakeIssuer]:
    server = FakeIssuer(test_ca, [rsa_key, ec_key])
    yield server
    server.stop()


def oidc_settings(issuer: FakeIssuer, **overrides: Any) -> OidcSettings:
    values: dict[str, Any] = {
        "issuer": issuer.issuer,
        "audience": AUDIENCE,
        "discovery_url": issuer.issuer + "/.well-known/openid-configuration",
        "algorithms": ("RS256", "ES256"),
        "role_claim": ("groups",),
        "ca_file": issuer.ca_file,
    }
    values.update(overrides)
    return OidcSettings(**values)
