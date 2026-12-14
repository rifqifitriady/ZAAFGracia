from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx2
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fake_node import FakeNode, hello
from oidc_issuer import AUDIENCE, FakeIssuer, SigningKey
from pki import TestCa
from psycopg import sql
from psycopg.conninfo import make_conninfo

from gateway_control.app import create_app
from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.settings import OidcSettings, Settings, load_settings
from gateway_control.store.migrate import load_migrations, migrate
from gateway_control.validate import GatewaydRunner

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
    started_here: bool = False  # True for the throwaway cluster this session started (Unix socket only)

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
        server = PgServer(f"host={sockets} port=5432 user=postgres dbname=postgres", started_here=True)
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


# --- the app -------------------------------------------------------------------------------------

BASE_URL = "http://127.0.0.1:8470"
ROLE_MAPPING: dict[str, Any] = {
    "global": {"gc-viewers": "viewer", "gc-editors": "editor", "gc-publishers": "publisher", "gc-admins": "admin"},
    "sets": {
        "payments": {"pay-viewers": "viewer", "pay-editors": "editor", "pay-publishers": "publisher", "pay-admins": "admin"}
    },
}


def write_config(directory: Path, *, dsn: str, issuer: FakeIssuer, gatewayd: Path, **overrides: Any) -> Path:
    dsn_file = directory / "dsn"
    dsn_file.write_text(dsn)
    dsn_file.chmod(0o600)
    document: dict[str, Any] = {
        "database": {"dsn_file": str(dsn_file)},
        "gatewayd": {"binary": str(gatewayd)},
        "oidc": {"issuer": issuer.issuer, "audience": AUDIENCE, "role_claim": ["groups"], "ca_file": str(issuer.ca_file)},
        "role_mapping": ROLE_MAPPING,
    }
    document.update(overrides)
    path = directory / "control-plane.json"
    path.write_text(json.dumps(document))
    return path


@pytest.fixture
def make_settings(tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path) -> Callable[..., Settings]:
    def make(*, dsn: str | None = None, gatewayd: Path | None = None, **overrides: Any) -> Settings:
        directory = Path(tempfile.mkdtemp(dir=tmp_path))
        path = write_config(directory, dsn=dsn or database, issuer=issuer, gatewayd=gatewayd or gatewayd_bin, **overrides)
        return load_settings(path)

    return make


@pytest.fixture
def make_app(make_settings: Callable[..., Settings], clock: FakeClock) -> Callable[..., FastAPI]:
    def make(*, settings: Settings | None = None, runner: GatewaydRunner | None = None) -> FastAPI:
        return create_app(settings or make_settings(), clock=clock, runner=runner)

    return make


@pytest.fixture
def make_client(make_app: Callable[..., FastAPI]) -> Iterator[Callable[..., TestClient]]:
    """Builds an app and enters its lifespan; every client is closed at the end of the test."""
    with contextlib.ExitStack() as stack:

        def make(*, raise_server_exceptions: bool = True, **app_options: Any) -> TestClient:
            client = TestClient(make_app(**app_options), base_url=BASE_URL, raise_server_exceptions=raise_server_exceptions)
            return stack.enter_context(client)

        yield make


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()


@pytest.fixture
def token_for(issuer: FakeIssuer, rsa_key: SigningKey) -> Callable[..., dict[str, str]]:
    """token_for("alice", "gc-editors") -> Authorization header for a token with those groups."""

    def make(subject: str, *groups: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {issuer.token(rsa_key, subject, groups=list(groups))}"}

    return make


async def run_app(app: FastAPI, scenario: Callable[[httpx2.AsyncClient], Any]) -> Any:
    """Runs `scenario(client)` against `app` in one event loop, so requests can really overlap."""
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE_URL) as http:
            return await scenario(http)


def example_document() -> dict[str, Any]:
    return json.loads(EXAMPLE_CONFIG.read_text())


def rows(dsn: str, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    with psycopg.connect(dsn, autocommit=True) as conn:
        return conn.execute(query, params).fetchall()


def execute(dsn: str, query: str, params: tuple[Any, ...] = ()) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(query, params)


def insert_set(dsn: str, name: str) -> str:
    """Creates a set directly in the database (before the API to create one exists)."""
    with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
        row = conn.execute("INSERT INTO deployment_sets (name) VALUES (%s) RETURNING id", (name,)).fetchone()
        assert row is not None
        conn.execute("INSERT INTO drafts (set_id) VALUES (%s)", (row[0],))
    return str(row[0])


def create_set(client: TestClient, headers: dict[str, str], name: str = "payments") -> str:
    response = client.post("/api/v1/deployment-sets", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def put_draft(client: TestClient, headers: dict[str, str], set_id: str, document: dict[str, Any], version: int) -> httpx2.Response:
    return client.put(
        f"/api/v1/deployment-sets/{set_id}/draft", json={"document": document}, headers={**headers, "If-Match": f'"{version}"'}
    )


def validate(client: TestClient, headers: dict[str, str], set_id: str) -> httpx2.Response:
    return client.post(f"/api/v1/deployment-sets/{set_id}/draft/validate", headers=headers)


def publish(client: TestClient, headers: dict[str, str], set_id: str, generation: int, draft_version: int) -> httpx2.Response:
    return client.post(
        f"/api/v1/deployment-sets/{set_id}/publish",
        json={"draft_version": draft_version},
        headers={**headers, "If-Match": f'"{generation}"'},
    )


# --- C2: node identities, publishing without the API, the distributor --------------------------


def register_node(dsn: str, node_id: str, set_id: str, description: str | None = None) -> None:
    execute(
        dsn,
        "INSERT INTO node_identities (node_id, set_id, description, created_by, updated_by) VALUES (%s, %s, %s, 'test', 'test')",
        (node_id, set_id, description),
    )


def publish_document(dsn: str, set_id: str, document: dict[str, Any]) -> int:
    """What C1's publish commits for `document` (revision, outbox row, NOTIFY), without the API and
    without `gatewayd check`, so distributor tests can publish anything. Returns the generation."""
    from gateway_control.store.drafts import canonical_bytes

    data = canonical_bytes(document)
    with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
        conn.execute("SELECT id FROM deployment_sets WHERE id = %s FOR UPDATE", (set_id,))
        row = conn.execute("SELECT coalesce(max(generation), 0) + 1 FROM revisions WHERE set_id = %s", (set_id,)).fetchone()
        assert row is not None
        generation = int(row[0])
        conn.execute(
            """INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version)
               VALUES (%s, %s, %s, %s, 'test', 0)""",
            (set_id, generation, hashlib.sha256(data).digest(), data),
        )
        conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, %s)", (set_id, generation))
        conn.execute("SELECT pg_notify('gateway_control_outbox', %s)", (set_id,))
    return generation


def restore_losing(dsn: str, set_id: str, from_generation: int) -> None:
    """A database restore that lost the set's revisions (and outbox rows) from `from_generation` on,
    while the distributor keeps running. As superuser, with the append-only triggers off."""
    with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute("DELETE FROM outbox WHERE set_id = %s AND generation >= %s", (set_id, from_generation))
        conn.execute("DELETE FROM revisions WHERE set_id = %s AND generation >= %s", (set_id, from_generation))


class RunningDistributor:
    """A real `Distributor` on its own event loop in a background thread."""

    def __init__(self, settings: Settings, *, listen: bool = True) -> None:
        from gateway_control.distributor.server import Distributor

        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

        async def make() -> Distributor:
            distributor = Distributor(settings, listen=listen)
            await distributor.start()
            return distributor

        self.distributor = self.call(make())
        assert self.distributor.port

    @property
    def port(self) -> int:
        return int(self.distributor.port or 0)

    def call(self, coroutine: Any, timeout: float = 30) -> Any:
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout)

    def wait_open(self, node_id: str, timeout: float = 10) -> None:
        """Waits until the distributor has accepted a stream for `node_id`."""
        deadline = time.monotonic() + timeout
        while node_id not in self.distributor.sessions.by_node:
            assert time.monotonic() < deadline, f"no stream for {node_id}"
            time.sleep(0.02)

    def tasks(self) -> int:
        """How many tasks the loop has (besides the one counting)."""

        async def count() -> int:
            return len(asyncio.all_tasks()) - 1

        return int(self.call(count()))

    def stop(self) -> None:
        """Stops the distributor, then ends what is left on the loop as `asyncio.run` does (gRPC's
        own per-call tasks), so no coroutine is destroyed while pending."""
        if self.loop.is_closed():
            return

        async def drain() -> None:
            left = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in left:
                task.cancel()
            await asyncio.gather(*left, return_exceptions=True)
            await asyncio.get_running_loop().shutdown_asyncgens()

        try:
            self.call(self.distributor.stop())
        finally:
            self.call(drain())
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(10)
            self.loop.close()


@pytest.fixture
def distributor_section(test_ca: TestCa) -> dict[str, Any]:
    """A `distributor` config section: server certificate for 127.0.0.1 from the test CA, which
    also issues node certificates; free ports."""
    server = test_ca.issue(f"distributor-{uuid.uuid4().hex[:8]}", ["127.0.0.1"])
    server.key_file.chmod(0o600)
    return {
        "listen": {"address": "127.0.0.1:0"},
        "health_address": "127.0.0.1:0",
        "tls_cert_file": str(server.cert_file),
        "tls_key_file": str(server.key_file),
        "client_ca_file": str(test_ca.ca_file),
    }


@pytest.fixture
def start_distributor(make_settings: Callable[..., Settings], distributor_section: dict[str, Any]) -> Iterator[Callable[..., RunningDistributor]]:
    started: list[RunningDistributor] = []

    def start(*, listen: bool = True, settings: Settings | None = None) -> RunningDistributor:
        running = RunningDistributor(settings or make_settings(distributor=distributor_section), listen=listen)
        started.append(running)
        return running

    yield start
    for running in reversed(started):
        running.stop()


@pytest.fixture
def connect_node(test_ca: TestCa) -> Iterator[Callable[..., FakeNode]]:
    """connect_node(distributor, "edge-1") opens a stream with a certificate for zaaf://node/edge-1
    and sends Hello. `uris`, `ca`, `not_before`/`not_after` and `first` change that."""
    nodes: list[FakeNode] = []

    def connect(
        running: RunningDistributor,
        node_id: str = "edge-1",
        *,
        uris: list[str] | None = None,
        ca: TestCa | None = None,
        not_before: datetime | None = None,
        not_after: datetime | None = None,
        first: pb.NodeMessage | None | str = "hello",
        **hello_fields: Any,
    ) -> FakeNode:
        label = f"{node_id}-{uuid.uuid4().hex[:8]}"
        cert = (ca or test_ca).issue_client(
            label, uris if uris is not None else [f"zaaf://node/{node_id}"], not_before=not_before, not_after=not_after
        )
        message = hello(node_id, **hello_fields) if first == "hello" else first
        node = FakeNode(running.port, test_ca.ca_file, cert.cert_file, cert.key_file, message)  # type: ignore[arg-type]
        nodes.append(node)
        return node

    yield connect
    for node in nodes:
        node.close()
