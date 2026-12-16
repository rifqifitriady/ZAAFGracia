"""The distributor's data path (C2 spec §7.2–§7.4): peer identity, required capabilities, snapshot
building and the outbox consumer, against real PostgreSQL 17 without gRPC."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable
from typing import Any
from uuid import UUID

import psycopg
import pytest
from conftest import execute, insert_set, publish_document, register_node, restore_losing, rows
from pki import TestCa

from gateway_control.distributor import capabilities, identity, outbox_consumer, snapshots
from gateway_control.distributor.outbox_consumer import OutboxConsumer
from gateway_control.distributor.snapshots import SetSnapshot
from gateway_control.store import outbox as outbox_store
from gateway_control.store.drafts import canonical_bytes
from gateway_control.store.pool import Database

DOCUMENT: dict[str, Any] = {"apiVersion": "gateway.example.org/v1alpha1", "kind": "GatewayConfig", "spec": {"routes": []}}


def doc(n: int) -> dict[str, Any]:
    return {**DOCUMENT, "metadata": {"name": f"gen-{n}"}}


# --- units ---------------------------------------------------------------------------------------


def test_the_peer_identity_is_the_single_node_uri(test_ca: TestCa) -> None:
    def context(uris: list[str]) -> dict[str, list[bytes]]:
        return {"x509_pem_cert": [test_ca.issue_client(f"u-{time.monotonic_ns()}", uris).cert_file.read_bytes()]}

    peer = identity.peer_identity(context(["zaaf://node/edge-1", "spiffe://x/y"]))
    assert peer.node_id == "edge-1"
    assert peer.serial == peer.serial.lower() and not peer.serial.startswith("0")
    for uris in ([], ["zaaf://node/a", "zaaf://node/b"], ["zaaf://node/Bad"]):
        with pytest.raises(identity.IdentityInvalid):
            identity.peer_identity(context(uris))
    with pytest.raises(identity.IdentityInvalid):
        identity.peer_identity({})


def test_required_capabilities_follow_the_document() -> None:
    assert capabilities.required_capabilities(DOCUMENT) == ["routing", "managed"]
    full = {
        "spec": {
            "listeners": [{"protocol": "HTTPS", "client_ip": {"trusted_proxies": ["10.0.0.0/8"]}}],
            "backends": [{"tls": {"enabled": True}}, {"health": {"passive": {"consecutive_failures": 5}}}],
            "policies": [{"kind": "jwt"}, {"kind": "local_rate_limit"}, {"kind": "ip_access"}, {"kind": "cors"}],
            "plugins": [{"id": "p"}, {"id": "q", "kind": "python"}],
            "plugin_servers": [{"id": "s"}],
        }
    }
    assert capabilities.required_capabilities(full) == list(capabilities.NAMES)


def test_a_backend_health_block_requires_upstream_health() -> None:
    """E3 merge note 6: a node without `upstream_health` is shown incompatible, never sent the document."""
    with_health = {"spec": {"backends": [{"id": "a"}, {"id": "b", "health": {"active": {"path": "/healthz"}}}]}}
    assert capabilities.required_capabilities(with_health) == ["routing", "managed", "upstream_health"]
    for backends in ([{"id": "a"}], [{"id": "a", "health": None}], [{"id": "a", "health": "on"}]):
        assert capabilities.required_capabilities({"spec": {"backends": backends}}) == ["routing", "managed"], backends


def test_edge_fields_require_their_capabilities() -> None:
    """E1a: a node without `client_ip`, `ip_access` or `cors` is shown incompatible, never sent the document."""
    client_ip = {"spec": {"listeners": [{"id": "l"}, {"id": "m", "client_ip": {"trusted_proxies": ["10.0.0.0/8"]}}]}}
    assert capabilities.required_capabilities(client_ip) == ["routing", "managed", "client_ip"]
    ip_access = {"spec": {"policies": [{"kind": "jwt"}, {"kind": "ip_access", "allow": ["10.0.0.0/8"]}]}}
    assert capabilities.required_capabilities(ip_access) == ["routing", "managed", "jwt", "ip_access"]
    cors = {"spec": {"policies": [{"kind": "cors"}]}}
    assert capabilities.required_capabilities(cors) == ["routing", "managed", "cors"]
    both = {"spec": {"policies": [{"kind": "cors"}, {"kind": "ip_access"}]}}
    assert capabilities.required_capabilities(both) == ["routing", "managed", "ip_access", "cors"]
    for listeners in ([{"id": "l"}], [{"id": "l", "client_ip": None}], [{"id": "l", "client_ip": "on"}], ["x"]):
        assert capabilities.required_capabilities({"spec": {"listeners": listeners}}) == ["routing", "managed"], listeners


def test_plugin_kinds_require_their_own_capability() -> None:
    """C4a: a Python entry or a plugin server needs `python_plugins` and not `lua_plugins`; a node
    without the name is shown incompatible, never sent a document it would NACK at parse time."""
    base = ["routing", "managed"]
    lua = {"spec": {"plugins": [{"id": "a"}]}}
    assert capabilities.required_capabilities(lua) == [*base, "lua_plugins"]
    explicit_lua = {"spec": {"plugins": [{"id": "a", "kind": "lua"}]}}
    assert capabilities.required_capabilities(explicit_lua) == [*base, "lua_plugins"]
    python = {"spec": {"plugins": [{"id": "a", "kind": "python"}], "plugin_servers": [{"id": "s"}]}}
    assert capabilities.required_capabilities(python) == [*base, "python_plugins"]
    both = {"spec": {"plugins": [{"id": "a"}, {"id": "b", "kind": "python"}]}}
    assert capabilities.required_capabilities(both) == [*base, "lua_plugins", "python_plugins"]
    # The Python entry comes first in the document and still sorts after `lua_plugins`.
    reversed_order = {"spec": {"plugins": [{"id": "b", "kind": "python"}, {"id": "a", "kind": "lua"}]}}
    assert capabilities.required_capabilities(reversed_order) == [*base, "lua_plugins", "python_plugins"]
    # A Python entry without any server is still a field an older node rejects.
    python_only = {"spec": {"plugins": [{"id": "b", "kind": "python"}]}}
    assert capabilities.required_capabilities(python_only) == [*base, "python_plugins"]
    # A server definition alone is already a field an older node would reject.
    servers_only = {"spec": {"plugin_servers": [{"id": "s"}]}}
    assert capabilities.required_capabilities(servers_only) == [*base, "python_plugins"]
    # Only `kind == "python"` is Python; every other object is Lua, as before the field existed.
    for kind in ("wasm", "Python", None, ["python"], 1):
        document = {"spec": {"plugins": [{"id": "a", "kind": kind}]}}
        assert capabilities.required_capabilities(document) == [*base, "lua_plugins"], kind
    assert capabilities.NAMES[-2:] == ("cors", "python_plugins")


def test_plugin_shapes_that_are_not_plugins_require_nothing() -> None:
    base = ["routing", "managed"]
    for plugins in (None, "p", 5, {"id": "a"}, {"kind": "python"}, [], ["x", 3, None], [[{"id": "a"}]]):
        assert capabilities.required_capabilities({"spec": {"plugins": plugins}}) == base, plugins
    for servers in (None, "s", 5, {"id": "s"}, [], ["s"], [None, 3]):
        assert capabilities.required_capabilities({"spec": {"plugin_servers": servers}}) == base, servers
    # Non-object entries are skipped, not counted: the one real Python entry still decides.
    mixed = {"spec": {"plugins": ["x", None, {"id": "b", "kind": "python"}], "plugin_servers": ["s"]}}
    assert capabilities.required_capabilities(mixed) == [*base, "python_plugins"]


# --- the consumer --------------------------------------------------------------------------------


class Consumer:
    """An `OutboxConsumer` on a private event loop; `published` records the fan-out, and
    `stamped` whether every outbox row of the set was delivered at that moment."""

    def __init__(self, dsn: str, *, listen: bool = True) -> None:
        self.dsn = dsn
        self.loop = asyncio.new_event_loop()
        self.db = Database(dsn, min_size=1, max_size=2)
        self.loop.run_until_complete(self.db.open())
        self.published: list[tuple[SetSnapshot, bool]] = []
        # (set id, key of the cached snapshot) for each `retract` report; None: the set was dropped.
        self.retracted: list[tuple[UUID, tuple[int, int, bytes] | None]] = []
        self.consumer = OutboxConsumer(self.db, dsn, self._publish, retract=self._retract, listen=listen)

    def _retract(self, set_id: UUID, current: SetSnapshot | None) -> None:
        self.retracted.append((set_id, current.key if current is not None else None))

    def _publish(self, snapshot: SetSnapshot) -> None:
        undelivered = rows(self.dsn, "SELECT count(*) FROM outbox WHERE set_id = %s AND delivered_at IS NULL", (snapshot.set_id,))
        self.published.append((snapshot, undelivered == [(0,)]))

    def run_pass(self) -> list[tuple[int, int]]:
        self.loop.run_until_complete(self.consumer.run_pass())
        return [(s.epoch, s.generation) for s, _ in self.published]

    def close(self) -> None:
        self.loop.run_until_complete(self.db.close())
        self.loop.close()


@pytest.fixture
def make_consumer(database: str) -> Any:
    made: list[Consumer] = []

    def make(**options: Any) -> Consumer:
        consumer = Consumer(database, **options)
        made.append(consumer)
        return consumer

    yield make
    for consumer in made:
        consumer.close()


def test_a_pass_builds_the_newest_snapshot_and_stamps_older_rows_first(database: str, make_consumer: Callable[..., Consumer]) -> None:
    set_id = insert_set(database, "payments")
    for n in (1, 2, 3):
        publish_document(database, set_id, doc(n))
    consumer = make_consumer()
    assert consumer.run_pass() == [(1, 3)]
    snapshot, stamped = consumer.published[0]
    assert stamped, "delivered_at is set and committed before fan-out"
    data = canonical_bytes(doc(3))
    assert (snapshot.document, snapshot.sha256, snapshot.required) == (data, hashlib.sha256(data).digest(), ("routing", "managed"))
    assert snapshot.snapshot_id == f"{set_id}/1/3"
    message = snapshot.message().snapshot
    assert (message.revision.source_id, message.revision.epoch, message.payload_format) == (
        f"control-plane:{set_id}", "1", "gateway.example.org/v1alpha1+json",
    )
    assert rows(database, "SELECT count(*) FROM outbox WHERE delivered_at IS NULL") == [(0,)]
    assert consumer.run_pass() == [(1, 3)], "nothing new: no second fan-out"


def test_passes_step_past_more_rows_than_one_claim(database: str, make_consumer: Callable[..., Consumer], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outbox_consumer, "CLAIM_LIMIT", 2)
    sets = [insert_set(database, f"set-{n}") for n in range(3)]
    for set_id in sets:
        publish_document(database, set_id, doc(1))
        publish_document(database, set_id, doc(2))
    consumer = make_consumer()
    assert sorted(consumer.run_pass()) == [(1, 2)] * 3
    assert rows(database, "SELECT count(*) FROM outbox WHERE delivered_at IS NULL") == [(0,)]


def test_a_digest_mismatch_leaves_the_row_and_sends_nothing(
    database: str, make_consumer: Callable[..., Consumer], capsys: pytest.CaptureFixture[str]
) -> None:
    corrupt, healthy = insert_set(database, "corrupt"), insert_set(database, "healthy")
    # As superuser: allow a stored document that does not hash to content_sha256.
    execute(database, "ALTER TABLE revisions DROP CONSTRAINT IF EXISTS revisions_sha_matches_document")
    with psycopg.connect(database, autocommit=True) as conn, conn.transaction():
        conn.execute(
            "INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version) VALUES (%s, 1, %s, %s, 't', 0)",
            (corrupt, hashlib.sha256(b"other").digest(), canonical_bytes(doc(1))),
        )
        conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, 1)", (corrupt,))
    publish_document(database, healthy, doc(1))
    consumer = make_consumer()
    assert [s.set_id for s, _ in consumer.published] == [] and consumer.run_pass() == [(1, 1)]
    assert str(consumer.published[0][0].set_id) == healthy
    assert rows(database, "SELECT set_id::text FROM outbox WHERE delivered_at IS NULL") == [(corrupt,)]
    assert '"event":"revision_digest_mismatch"' in capsys.readouterr().err
    assert consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(corrupt))) is None


def test_a_new_epoch_is_picked_up_without_an_outbox_row(database: str, make_consumer: Callable[..., Consumer]) -> None:
    set_id = insert_set(database, "payments")
    publish_document(database, set_id, doc(1))
    consumer = make_consumer()
    consumer.run_pass()
    execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (set_id,))
    assert consumer.run_pass() == [(1, 1), (2, 1)]


def test_a_set_never_published_has_no_snapshot(database: str, make_consumer: Callable[..., Consumer]) -> None:
    set_id = insert_set(database, "payments")
    consumer = make_consumer()
    assert consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id))) is None
    publish_document(database, set_id, doc(1))
    rebuilt = consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id)))
    assert rebuilt is not None and rebuilt.generation == 1


@pytest.mark.parametrize(("listen", "bound"), [(True, 2.0), (False, 7.0)])
def test_a_publish_wakes_the_consumer_within_the_bound(
    database: str, make_consumer: Callable[..., Consumer], listen: bool, bound: float
) -> None:
    set_id = insert_set(database, "payments")
    consumer = make_consumer(listen=listen)
    stop = asyncio.Event()

    async def scenario() -> float:
        task = asyncio.create_task(consumer.consumer.run(stop))
        await asyncio.sleep(1.0)  # the first pass and, with listen, the LISTEN connection
        committed = time.monotonic()
        await asyncio.to_thread(publish_document, database, set_id, doc(1))
        while not consumer.published:
            await asyncio.sleep(0.02)
        elapsed = time.monotonic() - committed
        stop.set()
        consumer.consumer.wake()
        await task
        return elapsed

    assert consumer.loop.run_until_complete(scenario()) <= bound


# --- beyond the brief ----------------------------------------------------------------------------


def test_the_peer_identity_follows_the_node_rule(test_ca: TestCa) -> None:
    """The same rule as gatewayd's `node_id_of`: every `zaaf:` URI (scheme in any case) is a
    candidate, exactly one is allowed, scheme and host compare case-insensitively, the id exactly."""

    def peer(uris: list[str]) -> identity.PeerIdentity:
        cert = test_ca.issue_client(f"r-{time.monotonic_ns()}", uris).cert_file.read_bytes()
        return identity.peer_identity({"x509_pem_cert": [cert]})

    for uris in (
        ["zaaf://node/Upper"],
        ["zaaf://node/-dash"],
        ["zaaf://node/"],
        ["zaaf://node/" + "a" * 64],
        ["zaaf://nodes/edge-1"],
        ["zaaf://node/edge-1/"],
        ["zaaf://node//edge-1"],
        ["zaaf://node/edge-1?x"],
        ["zaaf://node/edge%2d1"],
        ["zaaf:node/edge-1"],
        ["zaaf://node/Edge-1"],
        ["zaaf://node/edge-1 "],
        ["zaaf://node/edge-1", "ZAAF://node/edge-2"],
        ["zaaf://node/edge-1", "Zaaf://NODE/edge-1"],
        ["zaaf://node/edge-1", "zaaf://other/x"],
        ["https://node/edge-1", "zaaf-x://node/edge-1"],
    ):
        with pytest.raises(identity.IdentityInvalid):
            peer(uris)
    for uris, node_id in (
        (["ZAAF://node/edge-1"], "edge-1"),
        (["Zaaf://NODE/edge-1", "spiffe://x/y"], "edge-1"),
        (["zaaf://node/0-a", "https://zaaf/node"], "0-a"),
        (["zaaf://node/" + "a" * 63], "a" * 63),
    ):
        assert peer(uris).node_id == node_id
    issued = test_ca.issue_client("serial", ["zaaf://node/edge-1"])
    from cryptography import x509

    cert = x509.load_pem_x509_certificate(issued.cert_file.read_bytes())
    found = identity.peer_identity({"x509_pem_cert": [issued.cert_file.read_bytes()]})
    assert (found.serial, found.not_after) == (format(cert.serial_number, "x"), cert.not_valid_after_utc)
    for context in ({"x509_pem_cert": [b"not a certificate"]}, {"x509_pem_cert": []}, {"x509_pem_cert": [issued.cert_file.read_bytes()] * 2}):
        with pytest.raises(identity.IdentityInvalid):
            identity.peer_identity(context)


def test_required_capabilities_never_fail_on_odd_shapes() -> None:
    for document in (
        None,
        [],
        {"spec": []},
        {"spec": {"listeners": 5, "backends": "x", "policies": {"kind": "jwt"}, "plugins": "p"}},
        {"spec": {"listeners": ["HTTPS"], "backends": [{"tls": {"enabled": "true"}}, {"tls": True}], "policies": [3, {"kind": ["jwt"]}]}},
        {"spec": {"backends": [{"health": []}, {"health": True}]}},
        {"spec": {"plugins": [], "plugin_servers": []}},
        {"spec": {"plugin_servers": "s"}},
        {"spec": {"plugins": ["x", 3, None]}},
        {"spec": {"plugins": None, "plugin_servers": None}},
        {"spec": {"plugins": {"kind": "python"}, "plugin_servers": {"id": "s"}}},
        {"spec": {"listeners": [{"client_ip": []}, {"client_ip": 1}], "policies": [{"kind": "Cors"}, {"kind": None}]}},
    ):
        assert capabilities.required_capabilities(document) == ["routing", "managed"], document


def test_claim_after_steps_past_rows(database: str, make_consumer: Callable[..., Consumer]) -> None:
    set_id = insert_set(database, "payments")
    for n in (1, 2, 3):
        publish_document(database, set_id, doc(n))
    consumer = make_consumer()

    async def claims() -> tuple[list[int], list[int]]:
        async with consumer.db.connection() as conn, conn.transaction():
            every = await outbox_store.claim(conn, 10)
            later = await outbox_store.claim(conn, 10, after=every[0].id)
        return [item.generation for item in every], [item.generation for item in later]

    assert consumer.loop.run_until_complete(claims()) == ([1, 2, 3], [2, 3])


def test_a_stream_lookup_before_the_pass_does_not_swallow_the_fan_out(database: str, make_consumer: Callable[..., Consumer]) -> None:
    set_id = insert_set(database, "payments")
    consumer = make_consumer()
    lookup = consumer.consumer.snapshot_for
    assert consumer.loop.run_until_complete(lookup(UUID(set_id))) is None, "stream A opens before the first publish"
    publish_document(database, set_id, doc(1))
    found = consumer.loop.run_until_complete(lookup(UUID(set_id)))
    assert found is not None and found.generation == 1, "stream B opens before the pass and caches generation 1"
    assert consumer.run_pass() == [(1, 1)], "stream A still gets generation 1"
    assert consumer.run_pass() == [(1, 1)]


def test_a_fence_during_a_pass_keeps_the_newest_generation(
    database: str, make_consumer: Callable[..., Consumer], monkeypatch: pytest.MonkeyPatch
) -> None:
    set_id = insert_set(database, "payments")
    publish_document(database, set_id, doc(1))
    consumer = make_consumer()
    consumer.run_pass()
    publish_document(database, set_id, doc(2))
    real = snapshots.current_keys

    async def fenced_first(conn: Any, set_ids: list[UUID]) -> dict[UUID, tuple[int, int, bytes]]:
        # The fence commits after the outbox transaction and before the cache is reconciled.
        await asyncio.to_thread(execute, database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (set_id,))
        return await real(conn, set_ids)

    monkeypatch.setattr(snapshots, "current_keys", fenced_first)
    published = consumer.run_pass()
    assert published[-1] == (2, 2)
    cached = consumer.consumer.cache[UUID(set_id)]
    assert (cached.epoch, cached.generation) == (2, 2)


def test_a_document_that_is_not_json_does_not_block_other_sets(database: str, make_consumer: Callable[..., Consumer]) -> None:
    odd, healthy = insert_set(database, "odd"), insert_set(database, "healthy")
    data = b"\xff not json"
    with psycopg.connect(database, autocommit=True) as conn, conn.transaction():
        conn.execute(
            "INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version) VALUES (%s, 1, %s, %s, 't', 0)",
            (odd, hashlib.sha256(data).digest(), data),
        )
        conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, 1)", (odd,))
    publish_document(database, healthy, doc(1))
    consumer = make_consumer()
    assert consumer.run_pass() == [(1, 1), (1, 1)]
    by_set = {str(s.set_id): s for s, _ in consumer.published}
    assert by_set[odd].required == ("routing", "managed"), "the node's own checks NACK it"
    assert rows(database, "SELECT count(*) FROM outbox WHERE delivered_at IS NULL") == [(0,)]


def test_a_failing_fan_out_does_not_stop_the_others(
    database: str, make_consumer: Callable[..., Consumer], capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = insert_set(database, "first"), insert_set(database, "second")
    publish_document(database, first, doc(1))
    publish_document(database, second, doc(1))
    consumer = make_consumer()
    delivered: list[str] = []

    def publish(snapshot: SetSnapshot) -> None:
        if str(snapshot.set_id) == first:
            raise RuntimeError("boom")
        delivered.append(str(snapshot.set_id))

    consumer.consumer.publish = publish
    consumer.run_pass()
    assert delivered == [second]
    assert '"event":"fanout_failed"' in capsys.readouterr().err


def listen_backends(dsn: str) -> list[tuple[Any, ...]]:
    return rows(
        dsn,
        """SELECT pid FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()
           AND query LIKE 'LISTEN %%'""",
    )


async def until(predicate: Callable[[], bool], timeout: float) -> float:
    """Waits until `predicate()` holds; returns the seconds it took (fails after `timeout`)."""
    started = time.monotonic()
    while not predicate():
        assert time.monotonic() - started < timeout, "timed out"
        await asyncio.sleep(0.02)
    return time.monotonic() - started


def test_stop_ends_the_run_promptly_and_closes_the_listen_connection(database: str, make_consumer: Callable[..., Consumer]) -> None:
    consumer = make_consumer()
    stop = asyncio.Event()

    async def scenario() -> float:
        task = asyncio.create_task(consumer.consumer.run(stop))
        await until(lambda: consumer.consumer.listening, 5.0)
        assert len(listen_backends(database)) == 1
        stopped = time.monotonic()
        stop.set()  # no wake(): stop alone ends the wait
        await task
        return time.monotonic() - stopped

    assert consumer.loop.run_until_complete(scenario()) < 1.0
    assert not consumer.consumer.listening
    consumer.loop.run_until_complete(until(lambda: not listen_backends(database), 5.0))


def test_a_lost_listen_connection_reconnects_and_loses_no_publish(
    database: str, make_consumer: Callable[..., Consumer], capsys: pytest.CaptureFixture[str]
) -> None:
    set_id = insert_set(database, "payments")
    consumer = make_consumer()
    stop = asyncio.Event()

    async def scenario() -> float:
        task = asyncio.create_task(consumer.consumer.run(stop))
        await until(lambda: consumer.consumer.listening, 5.0)
        execute(database, "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() AND query LIKE 'LISTEN %%'")
        # Committed while the LISTEN connection is gone: the notification is lost.
        committed = time.monotonic()
        await asyncio.to_thread(publish_document, database, set_id, doc(1))
        await until(lambda: bool(consumer.published), 10.0)
        elapsed = time.monotonic() - committed
        await until(lambda: consumer.consumer.listening and len(listen_backends(database)) == 1, 5.0)
        stop.set()
        await task
        return elapsed

    assert consumer.loop.run_until_complete(scenario()) <= 7.0
    assert '"event":"listen_failed"' in capsys.readouterr().err


def test_registry_notifications_reach_on_registry(database: str, make_consumer: Callable[..., Consumer]) -> None:
    set_id = insert_set(database, "payments")
    consumer = make_consumer()
    heard: list[str] = []

    def on_registry(node_id: str) -> None:
        if node_id == "edge-0":
            raise RuntimeError("a failing callback must not end the listener")
        heard.append(node_id)

    consumer.consumer.on_registry = on_registry
    stop = asyncio.Event()

    async def scenario() -> None:
        task = asyncio.create_task(consumer.consumer.run(stop))
        await until(lambda: consumer.consumer.listening, 5.0)
        await asyncio.to_thread(register_node, database, "edge-0", set_id)
        await asyncio.to_thread(register_node, database, "edge-1", set_id)
        await until(lambda: heard == ["edge-1"], 5.0)
        stop.set()
        await task

    consumer.loop.run_until_complete(scenario())


# --- the database, not the cache, decides what is sent (spec §6, §7.3) ---------------------------


def sent(consumer: Consumer) -> list[tuple[int, int, bytes]]:
    return [(s.epoch, s.generation, s.document) for s, _ in consumer.published]


def test_after_a_restore_the_restored_history_is_sent_and_a_fence_makes_it_win(
    database: str, make_consumer: Callable[..., Consumer]
) -> None:
    """The reviewer's probe: the cache held generation 3, a restore lost generations 2 and 3, the
    operator published again and fenced. Every send must carry what `revisions` holds."""
    set_id = insert_set(database, "payments")
    for n in (1, 2, 3):
        publish_document(database, set_id, doc(n))
    consumer = make_consumer()
    assert consumer.run_pass() == [(1, 3)]
    restore_losing(database, set_id, 2)
    restored = {**DOCUMENT, "metadata": {"name": "restored-2"}}
    publish_document(database, set_id, restored)
    consumer.run_pass()
    assert sent(consumer)[1:] == [(1, 2, canonical_bytes(restored))], "the restored generation 2, not the lost 3"
    execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (set_id,))
    consumer.run_pass()
    assert sent(consumer)[2:] == [(2, 2, canonical_bytes(restored))], "the fence re-stamps the restored history"
    cached = consumer.consumer.cache[UUID(set_id)]
    assert (cached.epoch, cached.generation, cached.document) == (2, 2, canonical_bytes(restored))
    found = consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id)))
    assert found is not None and (found.snapshot_id, found.document) == (f"{set_id}/2/2", canonical_bytes(restored))
    assert consumer.run_pass() == [(1, 3), (1, 2), (2, 2)], "reconciled: nothing more to send"


def test_a_restore_without_a_publish_is_reconciled_on_the_next_hello_and_pass(
    database: str, make_consumer: Callable[..., Consumer]
) -> None:
    set_id = insert_set(database, "payments")
    for n in (1, 2, 3):
        publish_document(database, set_id, doc(n))
    consumer = make_consumer()
    consumer.run_pass()
    restore_losing(database, set_id, 2)
    found = consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id)))
    assert found is not None and (found.epoch, found.generation, found.document) == (1, 1, canonical_bytes(doc(1))), (
        "a new stream gets what revisions holds, not the cached generation 3"
    )
    consumer.run_pass()
    assert sent(consumer)[1:] == [(1, 1, canonical_bytes(doc(1)))], "no outbox row: the pass still reconciles the cache"
    execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (set_id,))
    consumer.run_pass()
    assert sent(consumer)[2:] == [(2, 1, canonical_bytes(doc(1)))]
    restore_losing(database, set_id, 1)
    consumer.run_pass()
    assert UUID(set_id) not in consumer.consumer.cache, "no revision left: nothing is cached or sent"
    assert consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id))) is None
    assert len(consumer.published) == 3


def test_a_pass_reports_each_replaced_or_dropped_set_once_with_its_final_snapshot(
    database: str, make_consumer: Callable[..., Consumer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review N1: the streams cancel a pending retry from these reports, so they must carry what
    the database holds at the end of the pass, not a claim's read that a stream's lookup overtook."""
    set_id = insert_set(database, "payments")
    sid = UUID(set_id)

    def key(n: int, document: dict[str, Any] | None = None) -> tuple[int, int, bytes]:
        return (1, n, hashlib.sha256(canonical_bytes(document or doc(n))).digest())

    publish_document(database, set_id, doc(1))
    consumer = make_consumer()
    consumer.run_pass()
    assert consumer.retracted == [(sid, key(1))]
    consumer.run_pass()
    assert consumer.retracted == [(sid, key(1))], "nothing changed: nothing reported"

    # A claim that read generation 2 while a stream's lookup already cached generation 3.
    publish_document(database, set_id, doc(2))
    stale = consumer.loop.run_until_complete(consumer.consumer.snapshot_for(sid))
    publish_document(database, set_id, doc(3))
    consumer.consumer.cache[sid] = consumer.loop.run_until_complete(consumer.consumer.snapshot_for(sid))  # the lookup's gen 3
    real = outbox_consumer.load_current
    calls = 0

    async def claim_reads_stale(conn: Any, wanted: UUID) -> SetSnapshot | None:
        nonlocal calls
        calls += 1
        return stale if calls == 1 else await real(conn, wanted)

    monkeypatch.setattr(outbox_consumer, "load_current", claim_reads_stale)
    consumer.run_pass()
    assert [s.generation for s, _ in consumer.published][-2:] == [2, 3], "the stale claim, then the reconcile"
    assert consumer.retracted[1:] == [(sid, key(3))], "one report, with what the database holds"

    restore_losing(database, set_id, 1)
    consumer.run_pass()
    assert consumer.retracted[2:] == [(sid, None)], "no revision left: dropped"


def test_a_lookup_reads_the_document_only_when_the_cached_key_is_stale(
    database: str, make_consumer: Callable[..., Consumer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review N2: a Hello for a cached set reads only (epoch, generation, sha) and reuses the cached
    snapshot when it matches, so a reconnect storm does not read and hash every document again.
    A changed key (a publish the pass has not seen, a restore, a fence) still reads `revisions`."""
    set_id = insert_set(database, "payments")
    sid = UUID(set_id)
    publish_document(database, set_id, doc(1))
    consumer = make_consumer()
    consumer.run_pass()
    loads: list[UUID] = []
    real = outbox_consumer.load_current

    async def counted(conn: Any, wanted: UUID) -> SetSnapshot | None:
        loads.append(wanted)
        return await real(conn, wanted)

    monkeypatch.setattr(outbox_consumer, "load_current", counted)
    lookup = consumer.consumer.snapshot_for
    cached = consumer.consumer.cache[sid]
    assert consumer.loop.run_until_complete(lookup(sid)) is cached
    assert loads == [], "the key matched: no document read"
    publish_document(database, set_id, doc(2))
    found = consumer.loop.run_until_complete(lookup(sid))
    assert found is not None and found.generation == 2 and loads == [sid], "a newer key: read from revisions"
    assert consumer.consumer.cache[sid] is cached, "replacing an entry stays the pass's job"
    restore_losing(database, set_id, 1)
    assert consumer.loop.run_until_complete(lookup(sid)) is None
    assert loads == [sid], "no revision left: nothing to read"
