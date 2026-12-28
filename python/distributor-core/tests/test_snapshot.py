"""`SetSnapshot`, the digest of a bundle and the `SetView` contract, without a host."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import UUID

import pytest

from gateway_distributor.digest import secrets_sha256
from gateway_distributor.snapshot import SecretOpenError
from gateway_distributor.testing import MemoryPin, MemoryPinRef, MemoryView, snapshot_of

SET = UUID(int=7)
VECTOR = Path(__file__).resolve().parents[3] / "contracts" / "config" / "test-vectors" / "secrets-sha256-v1.json"


def test_the_digest_matches_the_shared_vectors() -> None:
    cases = json.loads(VECTOR.read_text())["cases"]
    assert cases, "the vector file has cases"
    for case in cases:
        lines = [(s["id"], s["version"], hashlib.sha256(s["value"].encode()).digest()) for s in case["secrets"]]
        assert secrets_sha256(lines).hex() == case["secrets_sha256"], case["name"]


def test_a_snapshot_without_secrets_has_an_empty_digest_and_no_bundle() -> None:
    message = snapshot_of(SET, 3, max_stale_seconds=60).message()
    snapshot = message.snapshot
    assert (snapshot.deployment_set_id, snapshot.revision.generation, snapshot.max_stale_seconds) == (str(SET), 3, 60)
    assert (list(snapshot.secrets), bytes(snapshot.secrets_sha256)) == ([], b"")
    assert snapshot.runtime_config_json == b"{}"


def test_a_snapshot_with_pins_and_no_way_to_open_them_is_a_fault() -> None:
    pin = MemoryPin(MemoryPinRef("edge-key", 2, b"\x00" * 32), value=b"fake")
    with pytest.raises(SecretOpenError) as error:
        snapshot_of(SET, 1, pins=(pin,)).message()
    assert (error.value.secret_id, error.value.version) == ("edge-key", 2)
    assert "fake" not in repr(error.value) and "fake" not in str(error.value)


def test_the_key_and_the_id_identify_a_revision() -> None:
    snapshot = snapshot_of(SET, 5, epoch=2, document=b'{"a":1}')
    assert snapshot.snapshot_id == f"{SET}/2/5"
    assert snapshot.key == (2, 5, hashlib.sha256(b'{"a":1}').digest())


def test_a_view_answers_per_node_and_none_means_nothing() -> None:
    one, two = snapshot_of(SET, 1), snapshot_of(SET, 2)
    view = MemoryView(SET, default=two, per_node={"edge-1": one, "edge-2": None})
    assert (view.desired("edge-1"), view.desired("edge-2"), view.desired("edge-3")) == (one, None, two)
