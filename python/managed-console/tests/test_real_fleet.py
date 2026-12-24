"""The fleet helper itself (spec §18): a scripted node receives the canary revision and a NACK halts the rollout; a real
`gatewayd serve --managed` node applies a revision and the control plane sees it converge. Runs only with
ZAAF_MANAGED_REAL=1, like `test_real_control_plane.py`."""

from __future__ import annotations

import glob
import os
from collections.abc import Iterator

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("ZAAF_MANAGED_REAL") != "1", reason="set ZAAF_MANAGED_REAL=1 to run against the real control plane")

if os.environ.get("ZAAF_MANAGED_REAL") == "1":
    from fake_idp import FakeIdp, SigningKey
    from pki import TestCa
    from real_fleet import RealNode, nack, node_document, register_node, rollout_of, scripted_node, wait_for
    from real_stack import PgServer, RealStack, postgres_17, real_stack, variant


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture(scope="module")
def stack(pg: PgServer, tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealStack]:
    directory = tmp_path_factory.mktemp("fleet")
    ca = TestCa(directory)
    idp = FakeIdp(ca, SigningKey("rsa-1", "RS256"))
    try:
        with real_stack(directory, idp, pg=pg, ca=ca) as running:
            yield running
    finally:
        idp.stop()


def test_a_scripted_node_that_refuses_the_canary_halts_the_rollout(stack: RealStack) -> None:
    _, set_id = stack.fresh_set()
    register_node(stack, "fleet-nack", set_id, canary=True)
    node = scripted_node(stack, "fleet-nack")
    try:
        published = stack.publish(variant(11), 0, 0, set_id=set_id)
        rollout_id = published.json()["rollout"]["id"]
        assert published.json()["rollout"]["state"] == "canary"
        nack(node, "fleet-nack", node.snapshot(), code="BAD_ROUTE", pointer="/spec/routes/0")
        halted = wait_for(lambda: rollout_of(stack, set_id, rollout_id)["state"] == "halted", 30, "the rollout to halt")
        assert halted
        detail = rollout_of(stack, set_id, rollout_id)
        assert detail["halt_reason"] == [{"node_id": "fleet-nack", "code": "BAD_ROUTE", "pointer": "/spec/routes/0"}]
    finally:
        node.close()


def test_a_real_gatewayd_node_applies_the_canary_and_the_control_plane_promotes(stack: RealStack) -> None:
    _, set_id = stack.fresh_set()
    soak = stack.call("GET", f"/deployment-sets/{set_id}/policy", "root")
    changed = stack.call("PUT", f"/deployment-sets/{set_id}/policy", "root", json={"canary_soak_seconds": 0, "max_stale_seconds": None},
                         headers={"If-Match": soak.headers["ETag"]})
    assert changed.status_code == 200, changed.text
    register_node(stack, "fleet-real", set_id, canary=True)
    node = RealNode(stack, "fleet-real")
    try:
        published = stack.publish(node_document(node, 12), 0, 0, set_id=set_id)
        rollout_id = published.json()["rollout"]["id"]
        wait_for(lambda: rollout_of(stack, set_id, rollout_id)["state"] == "promoted", 60, "the rollout to be promoted")
        nodes = stack.call("GET", f"/deployment-sets/{set_id}/nodes", "root").json()
        (item,) = nodes["items"]
        assert item["connected"] and item["active"]["generation"] == 1 and item["converged"] is True
        assert rollout_of(stack, set_id, rollout_id)["promoted_by"] == "system:distributor"
    finally:
        node.stop()


def test_a_node_that_cannot_start_leaves_nothing_behind(stack: RealStack, monkeypatch: pytest.MonkeyPatch) -> None:
    """The node's directory holds its private key: it is removed on every failure path, also before the process exists."""
    import real_fleet

    def missing() -> None:
        raise FileNotFoundError("no gatewayd")

    before = set(glob.glob("/tmp/zgn-*"))
    monkeypatch.setattr(real_fleet, "gatewayd_binary", missing)
    with pytest.raises(FileNotFoundError):
        RealNode(stack, "fleet-missing")
    assert set(glob.glob("/tmp/zgn-*")) == before
