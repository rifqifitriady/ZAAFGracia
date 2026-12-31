"""The distributor's data path (C2 spec §7.2–§7.4, C3 spec §9): peer identity, required
capabilities, plan building and the outbox consumer, against real PostgreSQL 17 without gRPC."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from conftest import add_rollout, execute, insert_set, publish_document, register_node, restore_losing, rows
from pki import TestCa

from gateway_control import secret_refs
from gateway_control.distributor import capabilities, outbox_consumer, plan_cache
from gateway_control.distributor.outbox_consumer import OutboxConsumer
from gateway_control.distributor.plan_cache import SetPlan, SetSnapshot
from gateway_control.store import outbox as outbox_store
from gateway_control.store.drafts import canonical_bytes
from gateway_control.store.pool import Database

from gateway_distributor import identity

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


VECTORS = Path(__file__).resolve().parents[3] / "contracts/config/test-vectors/required-capabilities-v1.json"


def _vector_document(vector: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    document = copy.deepcopy(vector["base"])
    document["spec"]["policies"] = case["policies"]
    document["spec"]["routes"][0]["policy_ids"] = case["route_policy_ids"]
    if "credential_sets" in case:
        document["spec"]["credential_sets"] = case["credential_sets"]
    if "listeners" in case:
        document["spec"]["listeners"] = case["listeners"]
        document["spec"]["routes"][0]["listener_id"] = case["listeners"][0]["id"]
    if "response_cache_store" in case:
        document["spec"]["response_cache_store"] = case["response_cache_store"]
    return document


def test_required_capabilities_match_the_shared_capability_vector() -> None:
    vector = json.loads(VECTORS.read_text())
    assert len(vector["cases"]) >= 6
    assert any(case["required"].count("response_cache") for case in vector["cases"])
    for case in vector["cases"]:
        derived = capabilities.required_capabilities(_vector_document(vector, case))
        assert derived == case["required"], case["name"]
        assert set(derived) <= set(capabilities.NAMES), case["name"]


def test_required_capabilities_follow_the_document() -> None:
    assert capabilities.required_capabilities(DOCUMENT) == ["routing", "managed"]
    full = {
        "spec": {
            "listeners": [{"protocol": "HTTPS", "client_ip": {"trusted_proxies": ["10.0.0.0/8"]},
                           "tls": {"certificate_ref": "edge-cert", "private_key_ref": "edge-key"},
                           "client_auth": {"ca_file": "/etc/gateway/tls/clients.pem"}}],
            "backends": [{"tls": {"enabled": True}}, {"health": {"passive": {"consecutive_failures": 5}}}],
            "policies": [
                {"kind": "jwt", "identity": {}}, {"kind": "local_rate_limit"}, {"kind": "ip_access"}, {"kind": "cors"},
                {"kind": "authorization"}, {"kind": "client_cert", "credential_set": "certs"}, {"kind": "api_key"},
                {"kind": "jwt", "token_profile": "rfc9068"}, {"kind": "introspection"},
            ],
            "credential_sets": [{"id": "partners", "kind": "api_key"}, {"id": "certs", "kind": "client_cert"}],
            "routes": [{"id": "r", "filters": []}],
            "plugins": [{"id": "p"}, {"id": "q", "kind": "python"}],
            "plugin_servers": [{"id": "s"}],
            "response_cache_store": {},
        }
    }
    assert capabilities.required_capabilities(full, max_stale_seconds=1800) == list(capabilities.NAMES)
    assert "managed_staleness" not in capabilities.required_capabilities(full, max_stale_seconds=None)
    assert capabilities.required_capabilities(DOCUMENT, max_stale_seconds=0) == ["routing", "managed"]


def test_client_certificate_sets_are_required_by_either_the_policy_field_or_the_declaration() -> None:
    """A node without `client_cert_sets` is shown incompatible for a policy that names a key set, and as well for a
    declared set of that kind that no policy binds yet, so it is never offered such a set."""
    by_policy = {"spec": {"policies": [{"kind": "client_cert", "credential_set": "certs"}]}}
    assert capabilities.required_capabilities(by_policy) == ["routing", "managed", "client_cert", "client_cert_sets"]
    declared = {"spec": {"credential_sets": [{"id": "certs", "kind": "client_cert"}]}}
    assert capabilities.required_capabilities(declared) == ["routing", "managed", "credential_sets", "client_cert_sets"]
    keys_only = {"spec": {"credential_sets": [{"id": "partners", "kind": "api_key"}]}}
    assert capabilities.required_capabilities(keys_only) == ["routing", "managed", "credential_sets"]
    static_form = {"spec": {"policies": [{"kind": "client_cert", "mappings": []}]}}
    assert "client_cert_sets" not in capabilities.required_capabilities(static_form)
    for odd in ("x", None, [None], [{"id": "certs"}], [{"id": "certs", "kind": 7}]):
        assert "client_cert_sets" not in capabilities.required_capabilities({"spec": {"credential_sets": odd}}), odd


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


def test_route_filters_require_their_capability() -> None:
    """E1b: a node without `route_filters` rejects the `filters` key as unknown, so it is shown incompatible."""
    one = {"spec": {"routes": [{"id": "a"}, {"id": "b", "filters": [{"type": "url_rewrite", "hostname": "x.internal"}]}]}}
    assert capabilities.required_capabilities(one) == ["routing", "managed", "route_filters"]
    # An empty list is still a key an old node would refuse.
    empty = {"spec": {"routes": [{"id": "a", "filters": []}]}}
    assert capabilities.required_capabilities(empty) == ["routing", "managed", "route_filters"]
    # Every E1 capability together, in the order of `NAMES`.
    every = {"spec": {"policies": [{"kind": "cors"}], "routes": [{"filters": []}]}}
    assert capabilities.required_capabilities(every) == ["routing", "managed", "cors", "route_filters"]
    for routes in ([{"id": "a"}], [{"id": "a", "filters": None}], [{"id": "a", "filters": "on"}], [{"filters": {}}], ["x"], "x"):
        assert capabilities.required_capabilities({"spec": {"routes": routes}}) == ["routing", "managed"], routes


def test_jwt_identity_fields_require_their_capability() -> None:
    """E2b1: the `identity` block, `allow_any_authenticated` and `forward_credential` are unknown to a node
    without E2b1, which would NACK the document at parse time; a plain `jwt` policy keeps requiring `jwt` only."""
    base = ["routing", "managed", "jwt"]
    plain = {"spec": {"policies": [{"kind": "jwt"}]}}
    assert capabilities.required_capabilities(plain) == base
    fields = (
        {"identity": {}}, {"identity": {"scope_claims": []}}, {"allow_any_authenticated": False},
        {"forward_credential": True}, {"forward_credential": False},
    )
    for field in fields:
        document = {"spec": {"policies": [{"kind": "jwt", **field}]}}
        assert capabilities.required_capabilities(document) == [*base, "jwt_identity"], field
    # The rate-limit key `consumer` is unknown to an older node too.
    limit = {"spec": {"policies": [{"kind": "jwt"}, {"kind": "local_rate_limit", "key": "consumer"}]}}
    assert capabilities.required_capabilities(limit) == [*base, "local_rate_limit", "jwt_identity"]
    for key in ("client_ip", "jwt_subject"):
        old = {"spec": {"policies": [{"kind": "jwt"}, {"kind": "local_rate_limit", "key": key}]}}
        assert capabilities.required_capabilities(old) == [*base, "local_rate_limit"], key
    # The field on another kind is not an identity field of a jwt policy.
    other = {"spec": {"policies": [{"kind": "cors", "identity": {}}]}}
    assert capabilities.required_capabilities(other) == ["routing", "managed", "cors"]
    assert capabilities.NAMES.index("jwt_identity") < capabilities.NAMES.index("authorization")


def test_the_authorization_kind_requires_its_capability() -> None:
    """E2b1: a node without the `authorization` kind rejects the document at parse time."""
    document = {"spec": {"policies": [{"kind": "jwt"}, {"kind": "authorization"}]}}
    assert capabilities.required_capabilities(document) == ["routing", "managed", "jwt", "authorization"]
    both = {"spec": {"policies": [{"kind": "jwt", "identity": {}}, {"kind": "authorization"}]}}
    assert capabilities.required_capabilities(both) == ["routing", "managed", "jwt", "jwt_identity", "authorization"]
    other = {"spec": {"policies": [{"kind": "cors", "authorization": {}}]}}
    assert capabilities.required_capabilities(other) == ["routing", "managed", "cors"]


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
    # A server list, even an empty one, is a field an older node would reject.
    servers_only = {"spec": {"plugin_servers": [{"id": "s"}]}}
    assert capabilities.required_capabilities(servers_only) == [*base, "python_plugins"]
    assert capabilities.required_capabilities({"spec": {"plugin_servers": []}}) == [*base, "python_plugins"]
    # Only `kind == "python"` is Python; every other object is Lua, as before the field existed.
    for kind in ("wasm", "Python", None, ["python"], 1):
        document = {"spec": {"plugins": [{"id": "a", "kind": kind}]}}
        assert capabilities.required_capabilities(document) == [*base, "lua_plugins"], kind
    # A staleness limit sorts before `python_plugins`: emission order equals `NAMES` order.
    assert capabilities.required_capabilities(python, max_stale_seconds=60) == [*base, "managed_staleness", "python_plugins"]
    # The relative order is what matters; another branch may add names around these.
    ordered = ("route_filters", "managed_staleness", "python_plugins", "response_cache", "secret_bundle")
    assert [name for name in capabilities.NAMES if name in ordered] == list(ordered)


def test_the_response_cache_requires_its_own_capability() -> None:
    """E4a: the store object or a `response_cache` policy needs `response_cache`; a node without the name
    is shown incompatible, never sent a document it would NACK at parse time."""
    base = ["routing", "managed"]
    assert capabilities.required_capabilities({"spec": {"response_cache_store": {}}}) == [*base, "response_cache"]
    assert capabilities.required_capabilities(
        {"spec": {"policies": [{"id": "c", "kind": "response_cache"}]}}
    ) == [*base, "response_cache"]
    # It sorts after `python_plugins` and after the staleness limit: emission order equals `NAMES` order.
    both = {"spec": {"plugin_servers": [], "response_cache_store": {}}}
    assert capabilities.required_capabilities(both, max_stale_seconds=60) == [
        *base, "managed_staleness", "python_plugins", "response_cache",
    ]
    # Shapes that are not a store or a policy require nothing.
    for store in (None, [], "x", 5):
        assert capabilities.required_capabilities({"spec": {"response_cache_store": store}}) == base, store
    assert capabilities.required_capabilities({"spec": {"policies": [{"id": "j", "kind": "jwt"}]}}) == [*base, "jwt"]


def test_policy_shapes_that_are_not_a_response_cache_policy_require_nothing_for_it() -> None:
    base = ["routing", "managed"]
    for policies in (
        [{"id": "c", "kind": ["response_cache"]}],
        [{"id": "c", "kind": "Response_Cache"}],
        [{"id": "c", "kind": None}],
        [{"id": "c"}],
        [{"kind": 1}],
        "x",
        None,
        5,
        {"kind": "response_cache"},
        ["response_cache"],
        [None, 3, "response_cache"],
        [[{"id": "c", "kind": "response_cache"}]],
    ):
        assert capabilities.required_capabilities({"spec": {"policies": policies}}) == base, policies
    # A well-formed cache policy next to the malformed entries is still found.
    mixed = {"spec": {"policies": ["x", None, {"kind": ["response_cache"]}, {"id": "c", "kind": "response_cache"}]}}
    assert capabilities.required_capabilities(mixed) == [*base, "response_cache"]

def test_plugin_shapes_that_are_not_plugins_require_nothing() -> None:
    base = ["routing", "managed"]
    for plugins in (None, "p", 5, {"id": "a"}, {"kind": "python"}, [], ["x", 3, None], [[{"id": "a"}]]):
        assert capabilities.required_capabilities({"spec": {"plugins": plugins}}) == base, plugins
    for servers in (None, "s", 5, {"id": "s"}):
        assert capabilities.required_capabilities({"spec": {"plugin_servers": servers}}) == base, servers
    # Any list is the field an older node rejects, whatever it holds: the node's own check stays the authority.
    for servers in ([], ["s"], [None, 3]):
        assert capabilities.required_capabilities({"spec": {"plugin_servers": servers}}) == [*base, "python_plugins"], servers
    # Non-object entries are skipped, not counted: the one real Python entry still decides.
    mixed = {"spec": {"plugins": ["x", None, {"id": "b", "kind": "python"}], "plugin_servers": ["s"]}}
    assert capabilities.required_capabilities(mixed) == [*base, "python_plugins"]


# --- the consumer --------------------------------------------------------------------------------


class Consumer:
    """An `OutboxConsumer` on a private event loop; `published` records the fan-out (each plan's
    target snapshot), and `stamped` whether every outbox row of the set was delivered at that moment."""

    def __init__(self, dsn: str, *, listen: bool = True) -> None:
        self.dsn = dsn
        self.loop = asyncio.new_event_loop()
        self.db = Database(dsn, min_size=1, max_size=2)
        self.loop.run_until_complete(self.db.open())
        self.published: list[tuple[SetSnapshot, bool]] = []
        # (set id, key of the cached plan's target) for each `retract` report; None: the set was dropped.
        self.retracted: list[tuple[UUID, tuple[int, int, bytes] | None]] = []
        self.consumer = OutboxConsumer(self.db, dsn, self._publish, retract=self._retract, listen=listen)

    def _retract(self, set_id: UUID, current: SetPlan | None) -> None:
        self.retracted.append((set_id, current.target.key if current is not None else None))

    def _publish(self, built: SetPlan) -> None:
        undelivered = rows(self.dsn, "SELECT count(*) FROM outbox WHERE set_id = %s AND delivered_at IS NULL", (built.set_id,))
        self.published.append((built.target, undelivered == [(0,)]))

    def plan_for(self, set_id: UUID) -> SetPlan | None:
        return self.loop.run_until_complete(self.consumer.plan_for(set_id))

    def target_for(self, set_id: UUID) -> SetSnapshot | None:
        """What a new stream of a node on the target gets: the plan's target snapshot."""
        found = self.plan_for(set_id)
        return found.target if found is not None else None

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
        add_rollout(conn, corrupt, 1)
        conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, 1)", (corrupt,))
    publish_document(database, healthy, doc(1))
    consumer = make_consumer()
    assert [s.set_id for s, _ in consumer.published] == [] and consumer.run_pass() == [(1, 1)]
    assert str(consumer.published[0][0].set_id) == healthy
    assert rows(database, "SELECT set_id::text FROM outbox WHERE delivered_at IS NULL") == [(corrupt,)]
    assert '"event":"revision_digest_mismatch"' in capsys.readouterr().err
    assert consumer.target_for(UUID(corrupt)) is None


def test_a_new_epoch_is_picked_up_without_an_outbox_row(database: str, make_consumer: Callable[..., Consumer]) -> None:
    set_id = insert_set(database, "payments")
    publish_document(database, set_id, doc(1))
    consumer = make_consumer()
    consumer.run_pass()
    execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (set_id,))
    assert consumer.run_pass() == [(1, 1), (2, 1)]


def test_a_set_never_published_has_no_plan(database: str, make_consumer: Callable[..., Consumer]) -> None:
    set_id = insert_set(database, "payments")
    consumer = make_consumer()
    assert consumer.plan_for(UUID(set_id)) is None
    publish_document(database, set_id, doc(1))
    rebuilt = consumer.target_for(UUID(set_id))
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
        {"spec": {"plugin_servers": "s"}},
        {"spec": {"plugins": ["x", 3, None]}},
        {"spec": {"plugins": None, "plugin_servers": None}},
        {"spec": {"plugins": {"kind": "python"}, "plugin_servers": {"id": "s"}}},
        {"spec": {"listeners": [{"client_ip": []}, {"client_ip": 1}], "policies": [{"kind": "Cors"}, {"kind": None}]}},
        {"spec": {"routes": [{"filters": None}, {"filters": 1}, 3, {"filters": "x"}]}},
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
    assert consumer.plan_for(UUID(set_id)) is None, "stream A opens before the first publish"
    publish_document(database, set_id, doc(1))
    found = consumer.target_for(UUID(set_id))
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
    real = plan_cache.plan_keys

    async def fenced_first(conn: Any, set_ids: list[UUID]) -> dict[UUID, plan_cache.PlanKey]:
        # The fence commits after the outbox transaction and before the cache is reconciled.
        await asyncio.to_thread(execute, database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (set_id,))
        return await real(conn, set_ids)

    monkeypatch.setattr(plan_cache, "plan_keys", fenced_first)
    published = consumer.run_pass()
    assert published[-1] == (2, 2)
    cached = consumer.consumer.cache[UUID(set_id)]
    assert (cached.epoch, cached.target.generation) == (2, 2)


def test_a_document_that_is_not_json_does_not_block_other_sets(database: str, make_consumer: Callable[..., Consumer]) -> None:
    odd, healthy = insert_set(database, "odd"), insert_set(database, "healthy")
    data = b"\xff not json"
    with psycopg.connect(database, autocommit=True) as conn, conn.transaction():
        conn.execute(
            "INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version) VALUES (%s, 1, %s, %s, 't', 0)",
            (odd, hashlib.sha256(data).digest(), data),
        )
        add_rollout(conn, odd, 1)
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

    def publish(built: SetPlan) -> None:
        if str(built.set_id) == first:
            raise RuntimeError("boom")
        delivered.append(str(built.set_id))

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
    """The cache held generation 3, a restore lost generations 2 and 3, the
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
    cached = consumer.consumer.cache[UUID(set_id)].target
    assert (cached.epoch, cached.generation, cached.document) == (2, 2, canonical_bytes(restored))
    found = consumer.target_for(UUID(set_id))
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
    found = consumer.target_for(UUID(set_id))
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
    assert consumer.plan_for(UUID(set_id)) is None
    assert len(consumer.published) == 3


def test_a_pass_reports_each_replaced_or_dropped_set_once_with_its_final_snapshot(
    database: str, make_consumer: Callable[..., Consumer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The streams cancel a pending retry from these reports, so they must carry what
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
    stale = consumer.plan_for(sid)
    publish_document(database, set_id, doc(3))
    lookup = consumer.plan_for(sid)  # the lookup's gen 3
    assert lookup is not None
    consumer.consumer.cache[sid] = lookup
    real = outbox_consumer.load_plan
    calls = 0

    async def claim_reads_stale(conn: Any, wanted: UUID) -> SetPlan | None:
        nonlocal calls
        calls += 1
        return stale if calls == 1 else await real(conn, wanted)

    monkeypatch.setattr(outbox_consumer, "load_plan", claim_reads_stale)
    consumer.run_pass()
    assert [s.generation for s, _ in consumer.published][-2:] == [2, 3], "the stale claim, then the reconcile"
    assert consumer.retracted[1:] == [(sid, key(3))], "one report, with what the database holds"

    restore_losing(database, set_id, 1)
    consumer.run_pass()
    assert consumer.retracted[2:] == [(sid, None)], "no revision left: dropped"


def test_a_lookup_reads_the_document_only_when_the_cached_key_is_stale(
    database: str, make_consumer: Callable[..., Consumer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Hello for a cached set reads only the plan key and reuses the cached plan when it
    matches, so a reconnect storm does not read and hash every document again.
    A changed key (a publish the pass has not seen, a restore, a fence) still reads `revisions`."""
    set_id = insert_set(database, "payments")
    sid = UUID(set_id)
    publish_document(database, set_id, doc(1))
    consumer = make_consumer()
    consumer.run_pass()
    loads: list[UUID] = []
    real = outbox_consumer.load_plan

    async def counted(conn: Any, wanted: UUID) -> SetPlan | None:
        loads.append(wanted)
        return await real(conn, wanted)

    monkeypatch.setattr(outbox_consumer, "load_plan", counted)
    cached = consumer.consumer.cache[sid]
    assert consumer.plan_for(sid) is cached
    assert loads == [], "the key matched: no document read"
    publish_document(database, set_id, doc(2))
    found = consumer.target_for(sid)
    assert found is not None and found.generation == 2 and loads == [sid], "a newer key: read from revisions"
    assert consumer.consumer.cache[sid] is cached, "replacing an entry stays the pass's job"
    restore_losing(database, set_id, 1)
    assert consumer.plan_for(sid) is None
    assert loads == [sid], "no revision left: nothing to read"


# --- the test helpers keep `rollouts` consistent with `revisions` (plan decision 21) -------------


def consistency(database: str) -> dict[str, list[Any]]:
    """What must hold after any helper: one rollout per revision and no row outliving its revision."""
    return {
        "revisions_without_rollout": rows(
            database,
            "SELECT v.set_id::text, v.generation FROM revisions v "
            "WHERE NOT EXISTS (SELECT 1 FROM rollouts r WHERE r.set_id = v.set_id AND r.target_generation = v.generation)",
        ),
        "rollouts_without_revision": rows(
            database,
            "SELECT r.set_id::text, r.target_generation FROM rollouts r "
            "WHERE NOT EXISTS (SELECT 1 FROM revisions v WHERE v.set_id = r.set_id AND v.generation = r.target_generation)",
        ),
        "outbox_without_revision": rows(
            database,
            "SELECT o.set_id::text, o.generation FROM outbox o "
            "WHERE NOT EXISTS (SELECT 1 FROM revisions v WHERE v.set_id = o.set_id AND v.generation = o.generation)",
        ),
        "open_per_set": rows(database, "SELECT count(*) FROM rollouts WHERE state IN ('canary', 'blocked', 'halted') GROUP BY set_id HAVING count(*) > 1"),
    }


def test_a_helper_published_set_gets_a_promoted_rollout_per_revision_and_a_plan(
    database: str, make_consumer: Callable[..., Consumer]
) -> None:
    set_id = insert_set(database, "payments")
    for n in (1, 2, 3):
        publish_document(database, set_id, doc(n))
    assert rows(database, "SELECT target_generation, baseline_generation, mode, state, cardinality(cohort) FROM rollouts ORDER BY 1") == [
        (1, None, "immediate", "promoted", 0),
        (2, 1, "immediate", "promoted", 0),
        (3, 2, "immediate", "promoted", 0),
    ]
    assert not any(consistency(database).values())
    found = make_consumer().plan_for(UUID(set_id))
    assert found is not None and (found.target.generation, found.state) == (3, "promoted")
    assert found.desired("anyone") is found.target, "a promoted rollout: every node is on the target"


def test_a_helper_published_canary_supersedes_the_open_rollout_and_keeps_the_baseline(
    database: str, make_consumer: Callable[..., Consumer]
) -> None:
    set_id = insert_set(database, "payments")
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-1",), soak_seconds=60)
    publish_document(database, set_id, doc(3), cohort=("edge-1",))
    assert rows(database, "SELECT target_generation, baseline_generation, mode, state, soak_seconds FROM rollouts ORDER BY 1") == [
        (1, None, "immediate", "promoted", 300),
        (2, 1, "canary", "superseded", 60),
        (3, 1, "canary", "canary", 300),
    ], "the baseline is the newest promoted rollout, not the superseded canary"
    assert not any(consistency(database).values())
    found = make_consumer().plan_for(UUID(set_id))
    assert found is not None and found.baseline is not None
    assert (found.target.generation, found.baseline.generation) == (3, 1)
    assert (found.desired("edge-1"), found.desired("edge-2")) == (found.target, found.baseline)


def test_restore_losing_removes_a_revisions_rollout_and_outbox_row_together(database: str) -> None:
    set_id, other = insert_set(database, "payments"), insert_set(database, "orders")
    for n in (1, 2, 3):
        publish_document(database, set_id, doc(n))
    publish_document(database, other, doc(1))
    restore_losing(database, set_id, 2)
    assert rows(database, "SELECT generation FROM revisions WHERE set_id = %s ORDER BY 1", (set_id,)) == [(1,)]
    assert rows(database, "SELECT target_generation FROM rollouts WHERE set_id = %s ORDER BY 1", (set_id,)) == [(1,)]
    assert rows(database, "SELECT generation FROM outbox WHERE set_id = %s ORDER BY 1", (set_id,)) == [(1,)]
    assert rows(database, "SELECT count(*) FROM rollouts WHERE set_id = %s", (other,)) == [(1,)], "other sets are untouched"
    assert not any(consistency(database).values())
    publish_document(database, set_id, doc(4))  # the history continues from what the restore left
    assert rows(database, "SELECT target_generation, baseline_generation FROM rollouts WHERE set_id = %s ORDER BY 1", (set_id,)) == [(1, None), (2, 1)]
    restore_losing(database, set_id, 1)
    assert rows(database, "SELECT count(*) FROM rollouts WHERE set_id = %s", (set_id,)) == [(0,)]
    assert not any(consistency(database).values())


def test_restore_losing_reopens_the_rollout_a_lost_publish_had_superseded(database: str) -> None:
    set_id = insert_set(database, "payments")
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-1",))
    publish_document(database, set_id, doc(3))
    assert rows(database, "SELECT state FROM rollouts WHERE target_generation = 2") == [("superseded",)]
    restore_losing(database, set_id, 3)
    assert rows(database, "SELECT state, ended_at IS NULL, version FROM rollouts WHERE target_generation = 2") == [("canary", True, 3)]
    assert not any(consistency(database).values())


def test_restore_losing_leaves_the_constraints_enforced(database: str) -> None:
    """No `session_replication_role = replica`: foreign keys hold while it runs, and the append-only
    triggers it switched off are on again after it."""
    set_id = insert_set(database, "payments")
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2))
    restore_losing(database, set_id, 2)
    enabled = rows(
        database,
        "SELECT tgname, tgenabled FROM pg_trigger WHERE tgname IN "
        "('outbox_no_delete', 'rollouts_no_delete', 'rollouts_guard', 'revisions_append_only') ORDER BY 1",
    )
    assert enabled == [("outbox_no_delete", "O"), ("revisions_append_only", "O"), ("rollouts_guard", "O"), ("rollouts_no_delete", "O")]
    for statement in ("DELETE FROM outbox", "DELETE FROM rollouts", "DELETE FROM revisions"):
        with pytest.raises(psycopg.errors.RestrictViolation):
            execute(database, statement)
    # A revision that still has a rollout cannot be deleted behind its back (the foreign key is live).
    with psycopg.connect(database, autocommit=True) as conn, pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
        conn.execute("ALTER TABLE revisions DISABLE TRIGGER revisions_append_only")
        conn.execute("DELETE FROM revisions WHERE set_id = %s AND generation = 1", (set_id,))
    assert not any(consistency(database).values())


# --- the plan: states, later registrations, both documents verified ---------------------------


@pytest.mark.parametrize("state", ["canary", "blocked", "halted"])
def test_an_open_rollout_gives_the_cohort_the_target_and_every_other_node_the_baseline(
    database: str, make_consumer: Callable[..., Consumer], state: str
) -> None:
    set_id = insert_set(database, "payments")
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-1",))
    if state != "canary":
        execute(database, "UPDATE rollouts SET state = %s, version = version + 1 WHERE target_generation = 2", (state,))
    found = make_consumer().plan_for(UUID(set_id))
    assert found is not None and found.state == state and found.baseline is not None
    assert (found.target.generation, found.baseline.generation) == (2, 1)
    assert found.desired("edge-1") is found.target
    assert found.desired("edge-2") is found.baseline
    # A node registered after the plan was built is not in the frozen cohort: it gets the baseline.
    register_node(database, "edge-3", set_id)
    assert found.desired("edge-3") is found.baseline


def test_a_promoted_rollout_gives_every_node_the_target_even_one_registered_later(
    database: str, make_consumer: Callable[..., Consumer]
) -> None:
    set_id = insert_set(database, "payments")
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-1",))
    execute(database, "UPDATE rollouts SET state = 'promoted', version = version + 1 WHERE target_generation = 2")
    found = make_consumer().plan_for(UUID(set_id))
    assert found is not None
    assert (found.desired("edge-1"), found.desired("edge-2"), found.desired("edge-9")) == (found.target,) * 3


def test_a_corrupt_baseline_document_is_a_digest_mismatch_and_nothing_is_sent(
    database: str, make_consumer: Callable[..., Consumer], capsys: pytest.CaptureFixture[str]
) -> None:
    corrupt, healthy = insert_set(database, "corrupt"), insert_set(database, "healthy")
    execute(database, "ALTER TABLE revisions DROP CONSTRAINT IF EXISTS revisions_sha_matches_document")
    with psycopg.connect(database, autocommit=True) as conn, conn.transaction():
        conn.execute(
            "INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version) VALUES (%s, 1, %s, %s, 't', 0)",
            (corrupt, hashlib.sha256(b"other").digest(), canonical_bytes(doc(1))),
        )
        add_rollout(conn, corrupt, 1)
        conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, 1)", (corrupt,))
    publish_document(database, corrupt, doc(2), cohort=("edge-1",))  # a healthy target over the corrupt baseline
    publish_document(database, healthy, doc(1))
    consumer = make_consumer()
    assert consumer.run_pass() == [(1, 1)]
    assert [str(s.set_id) for s, _ in consumer.published] == [healthy]
    assert rows(database, "SELECT set_id::text, generation FROM outbox WHERE delivered_at IS NULL ORDER BY generation") == [(corrupt, 1), (corrupt, 2)]
    err = capsys.readouterr().err
    assert '"event":"revision_digest_mismatch"' in err and '"generation":1' in err
    assert consumer.plan_for(UUID(corrupt)) is None, "a new stream gets nothing for a set whose baseline does not verify"


def test_a_damaged_old_baseline_does_not_block_a_healthy_promoted_target(
    database: str, make_consumer: Callable[..., Consumer]
) -> None:
    """A promoted rollout's desired revision is its target for every node, so its baseline is neither
    read nor hashed: the plan holds one document, and a damaged old revision cannot stop the set."""
    set_id = insert_set(database, "payments")
    execute(database, "ALTER TABLE revisions DROP CONSTRAINT IF EXISTS revisions_sha_matches_document")
    with psycopg.connect(database, autocommit=True) as conn, conn.transaction():
        conn.execute(
            "INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version) VALUES (%s, 1, %s, %s, 't', 0)",
            (set_id, hashlib.sha256(b"other").digest(), canonical_bytes(doc(1))),
        )
        add_rollout(conn, set_id, 1)
        conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, 1)", (set_id,))
    publish_document(database, set_id, doc(2))  # promoted at once; its baseline is the damaged generation 1
    assert rows(database, "SELECT state, baseline_generation FROM rollouts WHERE target_generation = 2") == [("promoted", 1)]
    found = make_consumer().plan_for(UUID(set_id))
    assert found is not None and found.baseline is None
    assert (found.state, found.target.generation) == ("promoted", 2)
    assert found.desired("anyone") is found.target


class RacingConnection:
    """Runs a restore right after the first statement, as one committing between `load_plan`'s two."""

    def __init__(self, conn: Any, restore: Callable[[], None]) -> None:
        self.conn, self.restore, self.calls = conn, restore, 0

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        cursor = await self.conn.execute(*args, **kwargs)
        self.calls += 1
        if self.calls == 1:
            await asyncio.to_thread(self.restore)
        return cursor


def test_a_revision_removed_between_the_two_reads_of_a_plan_is_recoverable(
    database: str, make_consumer: Callable[..., Consumer], capsys: pytest.CaptureFixture[str]
) -> None:
    """A restore committed between the head read and the revisions read is not an
    internal error; like a digest mismatch, it sends nothing now and the next pass or Hello retries."""
    set_id = insert_set(database, "payments")
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2))
    consumer = make_consumer()

    async def load() -> None:
        async with consumer.db.connection() as conn, conn.transaction():
            raced = RacingConnection(conn, lambda: restore_losing(database, set_id, 2))
            await plan_cache.load_plan(raced, UUID(set_id))  # type: ignore[arg-type]

    with pytest.raises(plan_cache.DigestMismatch) as raised:
        consumer.loop.run_until_complete(load())
    assert isinstance(raised.value, plan_cache.RevisionMissing) and raised.value.generation == 2

    # And through the consumer: the lookup answers None, the pass leaves the rows undelivered.
    publish_document(database, set_id, doc(2))
    real = outbox_consumer.load_plan

    async def removed_between(conn: Any, wanted: UUID) -> SetPlan | None:
        return await real(RacingConnection(conn, lambda: restore_losing(database, set_id, 2)), wanted)

    consumer.consumer.cache.clear()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(outbox_consumer, "load_plan", removed_between)
        assert consumer.plan_for(UUID(set_id)) is None
        # The pass does not fail: it sends nothing for the lost generation 2 and then the restored history.
        assert consumer.run_pass() == [(1, 1)]
    err = capsys.readouterr().err
    assert '"event":"revision_missing"' in err and "outbox_pass_failed" not in err
    cached = consumer.consumer.cache[UUID(set_id)]
    assert cached.target.generation == 1


def test_a_listener_reference_requires_the_secret_bundle() -> None:
    document = {"spec": {"listeners": [{"id": "https", "protocol": "HTTPS",
                                        "tls": {"certificate_ref": "edge-cert", "private_key_ref": "edge-key"}}]}}
    assert capabilities.required_capabilities(document) == ["routing", "managed", "https_listeners", "secret_bundle"]
    files = {"spec": {"listeners": [{"id": "https", "protocol": "HTTPS",
                                     "tls": {"certificate_file": "/c", "private_key_file": "/k"}}]}}
    assert "secret_bundle" not in capabilities.required_capabilities(files)
    assert secret_refs.referenced_secret_ids(document) == ["edge-cert", "edge-key"]
    assert secret_refs.referenced_secret_ids({"spec": {"listeners": "nope"}}) == []
    assert secret_refs.referenced_secret_ids(None) == []
    odd = {"spec": {"listeners": [{"protocol": "HTTPS", "tls": {"certificate_ref": 5, "private_key_ref": None}},
                                  "nope", None, {"protocol": "HTTPS", "tls": "nope"}]}}
    assert secret_refs.references(odd) == []
    assert "secret_bundle" not in capabilities.required_capabilities(odd)


def test_references_on_a_plaintext_listener_are_not_references() -> None:
    """The node compiles `tls` for HTTPS listeners only, so a reference written on an HTTP listener names
    nothing there. Counting it here would pin a secret the node then refuses as SECRET_UNREFERENCED."""
    plain = {"spec": {"listeners": [{"id": "http", "protocol": "HTTP",
                                     "tls": {"certificate_ref": "edge-cert", "private_key_ref": "edge-key"}}]}}
    assert secret_refs.references(plain) == []
    assert secret_refs.referenced_secret_ids(plain) == []
    assert "secret_bundle" not in capabilities.required_capabilities(plain)


def test_credential_sets_and_the_api_key_kind_require_their_capabilities() -> None:
    """An older node would NACK `credential_sets` and the `api_key` kind at parse time, so it is shown incompatible."""
    declared = {"spec": {"credential_sets": [{"id": "partners", "kind": "api_key"}]}}
    assert capabilities.required_capabilities(declared) == ["routing", "managed", "credential_sets"]
    empty = {"spec": {"credential_sets": []}}  # an empty list is still a key an older node refuses
    assert capabilities.required_capabilities(empty) == ["routing", "managed", "credential_sets"]
    kind = {"spec": {"policies": [{"kind": "api_key"}]}}
    assert capabilities.required_capabilities(kind) == ["routing", "managed", "api_key"]
    both = {"spec": {"credential_sets": [{"id": "p"}], "policies": [{"kind": "api_key"}, {"kind": "authorization"}]}}
    derived = capabilities.required_capabilities(both)
    assert {"credential_sets", "api_key", "authorization"} <= set(derived)
    assert derived == [name for name in capabilities.NAMES if name in derived]  # always in the order of NAMES
    # Order is asserted between two names, never by position or by count.
    assert capabilities.NAMES.index("credential_sets") < capabilities.NAMES.index("api_key")
    for spec in ({"credential_sets": None}, {"credential_sets": "x"}, {"policies": [{"kind": "cors", "api_key": {}}]}):
        derived = capabilities.required_capabilities({"spec": spec})
        assert "credential_sets" not in derived and "api_key" not in derived


def test_a_client_ca_reference_is_a_reference_of_the_ca_bundle_kind() -> None:
    document = {"spec": {"listeners": [{"id": "https", "protocol": "HTTPS",
                                        "tls": {"certificate_ref": "edge-cert", "private_key_ref": "edge-key"},
                                        "client_auth": {"mode": "required", "ca_ref": "client-ca"}}]}}
    assert secret_refs.references(document) == [
        ("edge-cert", "/spec/listeners/0/tls/certificate_ref"),
        ("edge-key", "/spec/listeners/0/tls/private_key_ref"),
        ("client-ca", "/spec/listeners/0/client_auth/ca_ref"),
    ]
    assert [secret_refs.reference_kind(pointer) for _, pointer in secret_refs.references(document)] == [
        "tls_certificate", "tls_private_key", "ca_bundle"]
    assert capabilities.required_capabilities(document) == [
        "routing", "managed", "https_listeners", "secret_bundle", "client_auth"]
    # A CA file is not a secret; the block still needs a node that has the step.
    by_file = {"spec": {"listeners": [{"id": "https", "protocol": "HTTPS", "tls": {"certificate_file": "/c", "private_key_file": "/k"},
                                       "client_auth": {"ca_file": "/etc/gateway/tls/clients.pem"}}]}}
    assert secret_refs.references(by_file) == []
    assert capabilities.required_capabilities(by_file) == ["routing", "managed", "https_listeners", "client_auth"]
    # The reference on a plaintext listener names nothing, and a block of the wrong shape requires nothing.
    plain = {"spec": {"listeners": [{"id": "http", "protocol": "HTTP", "client_auth": {"ca_ref": "client-ca"}}]}}
    assert secret_refs.references(plain) == []
    assert "client_cert" not in capabilities.required_capabilities({"spec": {"policies": [{"kind": "jwt"}]}})
    assert capabilities.required_capabilities({"spec": {"listeners": [{"client_auth": "nope"}]}}) == ["routing", "managed"]
