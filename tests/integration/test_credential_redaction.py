"""End to end: the secret half of an API key reaches nothing but the one response that shows it (E2 spec 14).
A key is created, used, refused when altered, rotated and revoked against a real control plane and a real
`gatewayd --managed`; every output either side produces is then searched for the secret half in each form it
could take. The same search finds a key planted in an output, so a clean result means something."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from control_plane import ControlPlane, ManagedNode, keep_logs_on_failure, wait_for
from pgcluster import PgServer, postgres_17
from pki import TestCa
from test_api_key import Keys, code, keyed_document
from upstreams import free_port

__all__ = ["keep_logs_on_failure"]  # fixture

PREFIX = "zgk1_"
LOOKUP_CHARS = 16
WRONG_CANARY = "zcanary-wrong-key"


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture
def cp(pg: PgServer, tmp_path: Path, ca: TestCa) -> Iterator[ControlPlane]:
    control_plane = ControlPlane(pg, tmp_path, ca)
    yield control_plane
    control_plane.stop()


@pytest.fixture
def start_node(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., ManagedNode]]:
    started: list[ManagedNode] = []

    def start(node_id: str = "edge-1") -> ManagedNode:
        node = ManagedNode(ca, node_id, cp.port)
        started.append(node)
        return node

    yield start
    for node in started:
        node.stop()


def secret_half(key: str) -> str:
    assert key.startswith(PREFIX) and len(key) == len(PREFIX) + LOOKUP_CHARS + 52
    return key[len(PREFIX) + LOOKUP_CHARS :]


def renderings(key: str) -> dict[str, bytes]:
    """The whole key, its secret half as text and the 32 secret bytes raw, in hex (both cases), as a byte list and
    in standard and URL-safe base64."""
    half = secret_half(key)
    raw = base64.b32decode(half + "====")
    assert len(raw) == 32
    return {
        "key": key.encode(),
        "secret half": half.encode(),
        "secret half lower": half.lower().encode(),
        "raw": raw,
        "hex": raw.hex().encode(),
        "HEX": raw.hex().upper().encode(),
        "list": ", ".join(str(b) for b in raw).encode(),
        "base64": base64.b64encode(raw),
        "base64url": base64.urlsafe_b64encode(raw),
    }


def found_in(texts: dict[str, bytes], needles: dict[str, bytes]) -> set[str]:
    return {f"{where}: {name}" for where, data in texts.items() for name, needle in needles.items() if needle in data}


def test_the_secret_half_of_a_key_reaches_no_log_no_status_no_cache_and_no_database_row(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, tmp_path: Path
) -> None:
    keys = Keys(cp)
    keys.consumer("acme", ["orders:read"])
    created = keys.key("acme")
    answers = [json.dumps(created).encode()]
    node, port = start_node(), free_port()
    cp.publish(keys.set_id, keyed_document(node, port, echo))
    wait_for(lambda: code(port, created["key"]) == 200, 15, "the key to be accepted")
    altered = created["key"][:-1] + ("A" if not created["key"].endswith("A") else "B")
    assert code(port, altered) == 401 and code(port, WRONG_CANARY) == 401

    rotated = cp.call("POST", f"{keys.base}/partners/credentials/{created['id']}/rotate", json={"overlap_seconds": 3600})
    assert rotated.status_code == 201, rotated.text
    answers.append(rotated.content)
    second = rotated.json()
    wait_for(lambda: code(port, second["key"]) == 200, 15, "the rotated key to be accepted")
    keys.revoke(created["id"])
    wait_for(lambda: code(port, created["key"]) == 401, 15, "the revoked key to be refused")
    wait_for(lambda: cp.node(keys.set_id, "edge-1")["credentials"][0]["lag"] == 0, 15, "the node to report the new generation")

    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        tables = [row[0] for row in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")]
        dump = {f"table {name}": "\n".join(str(row) for row in conn.execute(f'SELECT * FROM "{name}"')).encode() for name in tables}
    texts: dict[str, bytes] = {
        **dump,
        "api log": (tmp_path / "api.stderr").read_bytes(),
        "distributor log": (tmp_path / "distributor.stderr").read_bytes(),
        "node log": node.log_path.read_bytes(),
        "node status": json.dumps(node.status()).encode(),
        "node metrics": node.metrics().encode(),
        "nodes api": json.dumps(cp.nodes(keys.set_id)).encode(),
        "credential list": cp.call("GET", f"{keys.base}/partners/credentials").content,
        "credential status": cp.call("GET", f"/deployment-sets/{keys.set_id}/credential-status").content,
        "consumer list": cp.call("GET", f"{keys.base}/partners/consumers").content,
    }
    for path in node.cache_dir.iterdir():
        if path.is_file():
            texts[f"cache {path.name}"] = path.read_bytes()
    assert "cache credentials.v1" in texts, "the node wrote no credential fence file"
    assert [name for name, data in texts.items() if not data and not name.startswith("table ")] == [], "an output that was searched is empty"
    assert len([name for name in texts if name.startswith("table ")]) >= 15, "the database dump is missing tables"

    needles = {f"{label} ({which})": value for which, key in (("first", created["key"]), ("second", second["key"])) for label, value in renderings(key).items()}
    needles["wrong-key canary"] = WRONG_CANARY.encode()
    assert found_in(texts, needles) == set()
    # The response that shows a key shows it once: the creating answer holds it, nothing later does.
    assert found_in({"create answers": b"\n".join(answers)}, needles) != set()
    # The scan can fail: the same search finds every rendering planted in an output.
    planted = {"planted": b"\n".join(value for key, value in needles.items())}
    assert {name.split(": ", 1)[1] for name in found_in(planted, needles)} == set(needles)
