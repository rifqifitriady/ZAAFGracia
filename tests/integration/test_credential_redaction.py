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
from test_api_key import Keys, altered, code, keyed_document, unknown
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


def render(cell: Any) -> bytes:
    """A database value as text a search can read: a `bytea` cell as its raw bytes and as contiguous hex in both cases
    (psycopg returns bytes, whose repr is neither), a list or a mapping cell by its parts."""
    if isinstance(cell, (bytes, bytearray, memoryview)):
        raw = bytes(cell)
        return b"|".join((raw, raw.hex().encode(), raw.hex().upper().encode()))
    if isinstance(cell, (list, tuple)):
        return b",".join(render(part) for part in cell)
    if isinstance(cell, dict):
        return b",".join(render(key) + b":" + render(value) for key, value in cell.items())
    return str(cell).encode()


def dump(conn: psycopg.Connection[Any], query: str, params: tuple[Any, ...] = ()) -> bytes:
    return b"\n".join(b"\t".join(render(cell) for cell in row) for row in conn.execute(query, params))  # type: ignore[arg-type]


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
    stranger = unknown()
    assert code(port, altered(created["key"])) == 401 and code(port, stranger) == 401 and code(port, WRONG_CANARY) == 401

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
        tables_text = {f"table {name}": dump(conn, f'SELECT * FROM "{name}"') for name in tables}
    texts: dict[str, bytes] = {
        **tables_text,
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
    # The scan can fail: the same search finds every rendering planted in an output, and a secret in a `bytea` cell
    # is found through the path the database dump takes.
    planted = {"planted": b"\n".join(value for key, value in needles.items())}
    assert {name.split(": ", 1)[1] for name in found_in(planted, needles)} == set(needles)
    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        as_bytea = {"planted bytea": dump(conn, "SELECT %s::bytea, %s::text[]", (renderings(created["key"])["raw"], [secret_half(created["key"])]))}
    assert {name.split(": ", 1)[1] for name in found_in(as_bytea, needles)} >= {"raw (first)", "hex (first)", "HEX (first)", "secret half (first)"}
