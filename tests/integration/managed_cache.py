"""Helpers for the C3 offline tests. Reads and crafts a managed node's disk cache (spec §10.2):
each file is one header line `zaaf-managed-cache 1 sha256=<hex>` (the SHA-256 of the body) and a
JSON body; tests move the persisted last contact into the past, as `gatewayd` has no test-clock
hook. Also the fake control plane on a fixed port (`Plane`), so it can go down and come back where
its nodes look for it."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from control_plane import ManagedNode, wait_for
from fake_control_plane import FakeControlPlane, pb, snapshot
from pki import TestCa
from upstreams import free_port

ACK = pb.APPLY_STATUS_ACK

HEADER = "zaaf-managed-cache 1 sha256="
SNAPSHOT, CONTACT = "snapshot.v1", "contact.v1"


def encode(body: dict[str, Any]) -> bytes:
    data = json.dumps(body, separators=(",", ":")).encode()
    return f"{HEADER}{hashlib.sha256(data).hexdigest()}\n".encode() + data


def read(path: Path) -> dict[str, Any]:
    """The body of a cache file whose header matches it."""
    header, _, data = path.read_bytes().partition(b"\n")
    assert header.decode() == f"{HEADER}{hashlib.sha256(data).hexdigest()}", f"bad header in {path}"
    return json.loads(data)


def write(path: Path, body: dict[str, Any]) -> None:
    """Replaces `path` atomically with a valid header, mode 0600, as the node writes it."""
    staged = path.with_name(f"{path.name}.test")
    staged.write_bytes(encode(body))
    staged.chmod(0o600)
    os.replace(staged, path)


def now_ms() -> int:
    return int(time.time() * 1000)


def set_contact(cache_dir: Path, seconds_ago: float) -> None:
    """Moves the persisted last contact `seconds_ago` into the past, for the snapshot's source, and
    the snapshot's `stored_at_ms` with it (it stands in when `contact.v1` is missing)."""
    snapshot = read(cache_dir / SNAPSHOT)
    at = now_ms() - int(seconds_ago * 1000)
    snapshot["stored_at_ms"] = min(snapshot["stored_at_ms"], at)
    write(cache_dir / SNAPSHOT, snapshot)
    write(cache_dir / CONTACT, {
        "kind": "contact",
        "node_id": snapshot["node_id"],
        "source_id": snapshot["revision"]["source_id"],
        "last_contact_at_ms": at,
    })


class Plane:
    """The fake control plane on one fixed port: `down()` stops it, `up()` starts a new one there."""

    def __init__(self, ca: TestCa) -> None:
        self.ca = ca
        self.issued = ca.issue("fake-cp", ["127.0.0.1"])
        self.fake: FakeControlPlane | None = FakeControlPlane(ca, self.issued, free_port())
        self.port = self.fake.port

    def __call__(self) -> FakeControlPlane:
        assert self.fake is not None, "the control plane is down"
        return self.fake

    def down(self) -> None:
        if self.fake is not None:
            self.fake.stop()
            self.fake = None

    def up(self) -> FakeControlPlane:
        self.down()
        self.fake = FakeControlPlane(self.ca, self.issued, self.port)
        return self.fake


@pytest.fixture
def plane(ca: TestCa) -> Iterator[Plane]:
    holder = Plane(ca)
    yield holder
    holder.down()


@pytest.fixture
def nodes() -> Iterator[list[ManagedNode]]:
    started: list[ManagedNode] = []
    yield started
    for node in started:
        node.stop()


def apply(fake: FakeControlPlane, data: bytes, generation: int, **kwargs: Any) -> pb.ApplyResult:
    fake.send(snapshot(data, epoch=1, generation=generation, **kwargs))
    return fake.result()


def served_and_cached(node: ManagedNode, plane: Plane, data: bytes, generation: int = 3, **kwargs: Any) -> None:
    assert plane().hello().node_id == node.node_id
    assert apply(plane(), data, generation, **kwargs).status == ACK
    wait_for(lambda: (node.cache_dir / SNAPSHOT).exists(), 10, "snapshot.v1")
    assert read(node.cache_dir / SNAPSHOT)["revision"]["generation"] == generation


def accepts(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False
