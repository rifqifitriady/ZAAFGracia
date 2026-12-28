from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fake_node import FakeNode, hello
from oidc_issuer import AUDIENCE, FakeIssuer, SigningKey
from pgcluster import PgServer, create_database, drop_database, postgres_17
from pki import TestCa
from psycopg import sql

from gateway_control.app import create_app
from gateway_control.settings import OidcSettings, Settings, load_settings
from gateway_control.store.migrate import load_migrations, migrate
from gateway_control.validate import GatewaydRunner

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb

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


@pytest.fixture(scope="session")
def pg() -> Iterator[PgServer]:
    """GATEWAY_CONTROL_TEST_DSN (CI), else a throwaway cluster from initdb on a private Unix socket."""
    with postgres_17() as server:
        yield server


@pytest.fixture(scope="session")
def migrated_template(pg: PgServer) -> Iterator[str]:
    """A database with every migration applied; each test clones it."""
    name = create_database(pg, "template0")
    with psycopg.connect(pg.dsn(name), autocommit=True) as conn:
        migrate(conn, load_migrations())
    yield name
    drop_database(pg, name)


@pytest.fixture
def database(pg: PgServer, migrated_template: str) -> Iterator[str]:
    """DSN of a fresh, migrated database."""
    name = create_database(pg, migrated_template)
    yield pg.dsn(name)
    drop_database(pg, name)


@pytest.fixture
def empty_database(pg: PgServer) -> Iterator[str]:
    """DSN of a fresh database with no schema at all."""
    name = create_database(pg, "template0")
    yield pg.dsn(name)
    drop_database(pg, name)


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


def add_rollout(conn: psycopg.Connection[Any], set_id: str, generation: int, *, cohort: tuple[str, ...] = (), soak_seconds: int = 300) -> str:
    """The rollout C3's publish creates for `generation` (C3 spec §4.2): it supersedes the open one;
    with a `cohort` it is a canary in state `canary`, without one an immediate, promoted rollout.
    Returns its id."""
    conn.execute(
        """UPDATE rollouts SET state = 'superseded', ended_at = now(), version = version + 1
           WHERE set_id = %s AND state IN ('canary', 'blocked', 'halted')""",
        (set_id,),
    )
    promoted = not cohort
    row = conn.execute(
        """INSERT INTO rollouts (set_id, target_generation, baseline_generation, mode, state, cohort, soak_seconds, created_by,
                                 promoted_by, promoted_at, ended_at)
           SELECT %s, %s, (SELECT max(target_generation) FROM rollouts WHERE set_id = %s AND state = 'promoted'), %s, %s, %s, %s, 'test',
                  CASE WHEN %s THEN 'test' END, CASE WHEN %s THEN now() END, CASE WHEN %s THEN now() END
           RETURNING id""",
        (set_id, generation, set_id, "immediate" if promoted else "canary", "promoted" if promoted else "canary", list(cohort),
         soak_seconds, promoted, promoted, promoted),
    ).fetchone()
    assert row is not None
    return str(row[0])


KEK_TEST = bytes(range(32))  # the key the `kek_file` fixture writes


def seed_secret(
    dsn: str, set_id: str, secret_id: str, value: bytes, *, kind: str = "tls_private_key", version: int = 1, kek: bytes = KEK_TEST
) -> bytes:
    """A stored secret version sealed the way the secret endpoints seal it, under `kek` (the test
    key by default). Returns the value's SHA-256."""
    from gateway_control.secret_keys import FileKeyWrap, value_aad

    sealed = FileKeyWrap({"kek-test": kek}, "kek-test").seal(value, aad=value_aad(UUID(set_id), secret_id, version, kind))
    digest = hashlib.sha256(value).digest()
    with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
        conn.execute(
            "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, %s, %s, 'test') ON CONFLICT DO NOTHING",
            (set_id, secret_id, kind),
        )
        conn.execute(
            """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key,
                                            wrap_nonce, kek_id, created_by)
               VALUES (%s, %s, %s, 'application/x-pem-file', %s, %s, %s, %s, %s, %s, 'test')""",
            (set_id, secret_id, version, digest, sealed.ciphertext, sealed.nonce, sealed.wrapped_key, sealed.wrap_nonce, sealed.kek_id),
        )
    return digest


def publish_document(
    dsn: str, set_id: str, document: dict[str, Any], *, max_stale_seconds: int | None = None, cohort: tuple[str, ...] = (),
    soak_seconds: int = 300, pins: tuple[tuple[str, int], ...] = (),
) -> int:
    """What publish commits for `document` (revision, its rollout, outbox row, NOTIFY), without the
    API and without `gatewayd check`, so distributor tests can publish anything. `pins` are
    `(secret id, version)` of stored versions the revision pins. Returns the generation."""
    from gateway_control.store.drafts import canonical_bytes

    data = canonical_bytes(document)
    with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
        conn.execute("SELECT id FROM deployment_sets WHERE id = %s FOR UPDATE", (set_id,))
        row = conn.execute("SELECT coalesce(max(generation), 0) + 1 FROM revisions WHERE set_id = %s", (set_id,)).fetchone()
        assert row is not None
        generation = int(row[0])
        conn.execute(
            """INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version, max_stale_seconds)
               VALUES (%s, %s, %s, %s, 'test', 0, %s)""",
            (set_id, generation, hashlib.sha256(data).digest(), data, max_stale_seconds),
        )
        for secret_id, version in pins:
            conn.execute(
                """INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256)
                   SELECT set_id, %s, secret_id, version, sha256 FROM secret_versions
                   WHERE set_id = %s AND secret_id = %s AND version = %s""",
                (generation, set_id, secret_id, version),
            )
        add_rollout(conn, set_id, generation, cohort=cohort, soak_seconds=soak_seconds)
        conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, %s)", (set_id, generation))
        conn.execute("SELECT pg_notify('gateway_control_outbox', %s)", (set_id,))
    return generation


def restore_losing(dsn: str, set_id: str, from_generation: int) -> None:
    """A database restore that lost the set's revisions (with their rollouts and outbox rows) from
    `from_generation` on, while the distributor keeps running; what is left is what a restore of
    an earlier backup holds.

    As superuser, in one transaction. Only the append-only triggers that would reject these deletes
    are switched off (and back on before the commit); the foreign keys stay enforced, so a rollout
    or outbox row that would outlive its revision fails the restore instead of hiding. The rows go
    children first: outbox, rollouts, revisions. A rollout the lost ones had superseded was open in
    that backup, so the newest rollout left is reopened (`canary`, its cohort frozen) rather than
    left `superseded`, which is never a set's newest rollout (spec §4.5)."""
    switched = (
        ("outbox", "outbox_no_delete"),
        ("rollouts", "rollouts_no_delete"),
        ("rollouts", "rollouts_guard"),
        ("revisions", "revisions_append_only"),
        ("revision_secrets", "revision_secrets_append_only"),
    )
    with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
        for table, trigger in switched:
            conn.execute(sql.SQL("ALTER TABLE {} DISABLE TRIGGER {}").format(sql.Identifier(table), sql.Identifier(trigger)))
        conn.execute("DELETE FROM outbox WHERE set_id = %s AND generation >= %s", (set_id, from_generation))
        conn.execute("DELETE FROM rollouts WHERE set_id = %s AND target_generation >= %s", (set_id, from_generation))
        conn.execute("DELETE FROM revision_secrets WHERE set_id = %s AND generation >= %s", (set_id, from_generation))
        conn.execute("DELETE FROM revisions WHERE set_id = %s AND generation >= %s", (set_id, from_generation))
        conn.execute(
            """UPDATE rollouts SET state = 'canary', version = version + 1, ended_at = NULL, gate_since = NULL
               WHERE set_id = %s AND state = 'superseded'
                 AND target_generation = (SELECT max(target_generation) FROM rollouts WHERE set_id = %s)""",
            (set_id, set_id),
        )
        for table, trigger in switched:
            conn.execute(sql.SQL("ALTER TABLE {} ENABLE TRIGGER {}").format(sql.Identifier(table), sql.Identifier(trigger)))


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
def kek_file(tmp_path: Path) -> Path:
    path = tmp_path / "kek-test.key"
    path.write_bytes(bytes(range(32)))
    path.chmod(0o600)
    return path


@pytest.fixture
def secrets_section(kek_file: Path) -> dict[str, Any]:
    """A `secrets` config section with one key file (use as `make_settings(secrets=secrets_section)`)."""
    return {"keks": {"kek-test": str(kek_file)}, "active": "kek-test"}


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
