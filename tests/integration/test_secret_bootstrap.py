"""C3 plan checkbox 3 (spec §16.3): a managed node restarted while the control plane is down
serves its disk cache, with and without the mounted TLS files, and keeps its fencing state; the
paths a snapshot names stay inside `files.allowed_roots`; the first prepare has a deadline. A real
`gatewayd --managed` against the fake control plane, which is stopped and started again on the
port the node knows."""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import ssl
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

import managed_cache
from conftest import backend, gatewayd_bin
from control_plane import ManagedNode, document, keep_logs_on_failure, wait_for
from fake_control_plane import SET_ID, pb
from managed_cache import Plane, accepts, apply, nodes, plane, served_and_cached
from pki import Issued, TestCa
from upstreams import free_port

__all__ = ["keep_logs_on_failure", "nodes", "plane"]  # fixtures

ACK, NACK = pb.APPLY_STATUS_ACK, pb.APPLY_STATUS_NACK
OTHER_SET = "0b7c2f61-2f5e-4c0a-8a0e-5e1b9d7f3c42"
CANARY = "zcanary-secret-c3b-cache"


def http_doc(node: ManagedNode, port: int, echo: Any, **spec: Any) -> bytes:
    return json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address)], **spec)).encode()


def https_doc(node: ManagedNode, port: int, echo: Any, tls: Issued) -> bytes:
    doc = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    doc["spec"]["listeners"][0].update(
        protocol="HTTPS", tls={"certificate_file": str(tls.cert_file), "private_key_file": str(tls.key_file)}
    )
    return json.dumps(doc).encode()


def get(port: int, scheme: str = "http", verify: Any = False) -> httpx.Response:
    return httpx.get(f"{scheme}://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5, verify=verify)


def last_load(node: ManagedNode) -> dict[str, Any]:
    return node.managed()["cache"]["last_load"]


def reload_counts(node: ManagedNode) -> list[str]:
    return sorted(line for line in node.metrics().splitlines() if line.startswith("gatewayd_reload_total"))


def restart_offline(node: ManagedNode, plane: Plane) -> None:
    node.stop()
    plane.down()
    node.start()


def test_cache_with_mounted_tls_serves_after_the_wait_then_the_control_plane_confirms_it(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    tls = ca.issue("listener", ["127.0.0.1"])
    data = https_doc(node, port, echo, tls)
    served_and_cached(node, plane, data)
    restart_offline(node, plane)
    started = time.monotonic()
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})
    wait_for(lambda: node.ready()[0] == 200, 20, "ready from the cache")
    assert time.monotonic() - started >= 1.5, "the 2 s startup wait was skipped"
    managed = node.managed()
    assert (managed["state"], managed["startup"]["source"]) == ("active_from_cache", "cache")
    assert managed["cache"]["last_load"]["result"] == "servable"
    assert node.events("startup_wait_expired") and node.events("cache_applied")
    context = ssl.create_default_context(cafile=str(ca.ca_file))
    assert get(port, "https", context).status_code == 200
    reloads = reload_counts(node)
    fake = plane.up()
    assert fake.hello().active_revision.generation == 3
    assert apply(fake, data, 3).status == ACK  # a duplicate: no re-apply
    wait_for(lambda: node.managed()["state"] == "active", 10, "state active")
    assert reload_counts(node) == reloads, "the duplicate was applied again"
    assert node.managed()["active"]["generation"] == 3
    assert "gatewayd_managed_serving_from_cache 0" in node.metrics()
    # Control: the counter moves for a real change, so the equality above could have failed.
    changed = https_doc(node, port, echo, tls).replace(b'"echo-a"', b'"echo-b"')
    assert changed != data
    assert apply(fake, changed, 4).status == ACK
    assert reload_counts(node) != reloads, "gatewayd_reload_total does not move on an apply"


def test_the_default_wait_applies_the_cache_no_earlier_than_15_s(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, startup_wait=None)
    nodes.append(node)
    port = free_port()
    served_and_cached(node, plane, http_doc(node, port, echo))
    node.stop()
    plane.down()
    started = time.monotonic()
    node.start()
    wait_for(lambda: node.ready()[0] == 200, 40, "ready from the cache")
    assert time.monotonic() - started >= 15
    assert node.managed()["startup"]["wait_seconds"] == 15


def test_a_missing_listener_key_binds_nothing_until_restored_and_sighup(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    tls = ca.issue("listener", ["127.0.0.1"])
    served_and_cached(node, plane, https_doc(node, port, echo, tls))
    node.stop()
    plane.down()
    hidden = tls.key_file.with_suffix(".hidden")
    tls.key_file.rename(hidden)
    node.start()
    wait_for(lambda: node.events("cache_apply_failed"), 20, "cache_apply_failed")
    assert node.events("cache_apply_failed")[-1]["error_codes"] == ["TLS_UNAVAILABLE"]
    assert last_load(node)["result"] == "servable"
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})
    assert not accepts(port), "a listener was bound without its key"
    hidden.rename(tls.key_file)
    node.signal(signal.SIGHUP)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready after SIGHUP")
    assert node.managed()["state"] == "active_from_cache"


def test_http_only_without_tls_files_is_ready_from_the_cache(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    served_and_cached(node, plane, http_doc(node, port, echo))
    restart_offline(node, plane)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready from the cache")
    assert get(port).status_code == 200


def test_a_missing_upstream_ca_file_binds_nothing(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    upstream_ca = Path(ca.directory) / "upstream-ca.pem"
    shutil.copy(ca.ca_file, upstream_ca)
    tls = {"enabled": True, "server_name": "echo.internal", "ca_file": str(upstream_ca)}
    data = json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address, tls=tls)])).encode()
    served_and_cached(node, plane, data)
    node.stop()
    plane.down()
    upstream_ca.unlink()
    node.start()
    wait_for(lambda: node.events("cache_apply_failed"), 20, "cache_apply_failed")
    assert node.events("cache_apply_failed")[-1]["error_codes"], "cache_apply_failed names no code"
    assert last_load(node)["result"] == "servable"
    assert not accepts(port)
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})


def test_without_a_cache_the_node_waits_as_in_c2(ca: TestCa, plane: Plane, nodes: list[ManagedNode]) -> None:
    plane.down()
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    time.sleep(3)
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})
    assert last_load(node)["result"] == "absent"


@pytest.mark.parametrize("damage, reason", [
    ("header", "checksum"),
    ("truncate", "checksum"),
    ("node", "node_mismatch"),
    ("mode", "permissions"),
    ("symlink", "permissions"),
])
def test_a_corrupt_cache_is_set_aside_and_not_served(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, damage: str, reason: str
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    served_and_cached(node, plane, http_doc(node, free_port(), echo))
    node.stop()
    plane.down()
    path = node.cache_dir / managed_cache.SNAPSHOT
    raw = path.read_bytes()
    if damage == "header":
        at = len(managed_cache.HEADER)  # the first hex digit of the digest
        path.write_bytes(raw[:at] + (b"1" if raw[at:at + 1] == b"0" else b"0") + raw[at + 1:])
    elif damage == "truncate":
        path.write_bytes(raw[: len(raw) // 2])
    elif damage == "node":
        body = managed_cache.read(path)
        body["node_id"] = "edge-2"
        managed_cache.write(path, body)
    elif damage == "mode":
        path.chmod(0o644)
    else:
        real = node.dir / "elsewhere.v1"
        path.rename(real)
        path.symlink_to(real)
    node.start()
    wait_for(lambda: node.managed().get("cache", {}).get("last_load"), 10, "the cache load")
    assert (last_load(node)["result"], last_load(node)["reason"]) == ("rejected", reason)
    assert (node.cache_dir / "snapshot.v1.rejected").exists()
    rejected = node.events("cache_rejected")[-1]
    assert (rejected["file"], rejected["reason"]) == ("snapshot.v1", reason)
    time.sleep(3)
    assert node.ready()[0] == 503


def test_an_open_cache_directory_exits_1(ca: TestCa, plane: Plane) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, start=False)
    node.cache_dir.mkdir(mode=0o755)
    node.cache_dir.chmod(0o755)
    out = subprocess.run(
        [str(gatewayd_bin()), "serve", "--managed", str(node.bootstrap), "--output", "json"],
        capture_output=True, timeout=30,
    )
    assert out.returncode == 1
    error = json.loads(out.stdout)["errors"][0]
    assert (error["code"], error["pointer"]) == ("CACHE_DIRECTORY_INVALID", "/cache/directory")


def test_missing_identity_files_exit_3(ca: TestCa, plane: Plane) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, start=False)
    node.key_file.unlink()
    out = subprocess.run(
        [str(gatewayd_bin()), "serve", "--managed", str(node.bootstrap), "--output", "json"],
        capture_output=True, timeout=30,
    )
    assert out.returncode == 3
    assert json.loads(out.stdout)["errors"][0]["code"] == "IDENTITY_UNAVAILABLE"


def test_with_the_control_plane_up_its_snapshot_is_first_and_new_listeners_bind(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, startup_wait=5)
    nodes.append(node)
    old_port, new_port = free_port(), free_port()
    served_and_cached(node, plane, http_doc(node, old_port, echo))
    node.stop()
    node.start()
    assert plane().hello().active_revision.generation == 0
    assert apply(plane(), http_doc(node, new_port, echo), 4).status == ACK
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    assert get(new_port).status_code == 200
    assert not accepts(old_port)
    assert node.managed()["startup"]["source"] == "control_plane"
    assert node.events("cache_applied") == []


def test_a_restored_older_generation_is_refused_after_a_restart_and_the_cache_serves(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, startup_wait=30)
    nodes.append(node)
    port = free_port()
    data = http_doc(node, port, echo)
    served_and_cached(node, plane, data, generation=7)
    node.stop()
    node.start()
    plane().hello()
    result = apply(plane(), data, 6)
    assert (result.status, result.errors[0].code) == (NACK, "GENERATION_STALE")
    wait_for(lambda: node.ready()[0] == 200, 10, "the cache, long before the 30 s wait")
    assert node.managed()["active"]["generation"] == 7
    assert plane().hello().active_revision.generation == 7, "the reconnect reports the cached revision"


def test_a_moved_node_takes_the_new_set_and_never_falls_back_to_the_old_cache(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, startup_wait=3)
    nodes.append(node)
    port = free_port()
    data = http_doc(node, port, echo)
    served_and_cached(node, plane, data)
    node.stop()
    node.start()
    plane().hello()
    bad = json.loads(data)
    bad["spec"]["backends"][0]["tls"] = {"enabled": True, "server_name": "x", "ca_file": str(node.dir / "absent.pem")}
    moved = apply(plane(), json.dumps(bad).encode(), 1, set_id=OTHER_SET)
    assert moved.status == NACK
    assert node.events("source_changed")
    time.sleep(5)
    assert node.ready()[0] == 503, "the old set's cache was served"
    assert apply(plane(), data, 1, set_id=OTHER_SET).status == ACK
    wait_for(lambda: managed_cache.read(node.cache_dir / managed_cache.SNAPSHOT)["deployment_set_id"] == OTHER_SET, 10, "the new set's cache")


def test_paths_outside_the_allowed_roots_are_refused(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, tmp_path_factory: pytest.TempPathFactory
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    plane().hello()
    port = free_port()
    outside = tmp_path_factory.mktemp("outside")
    tls = ca.issue("listener", ["127.0.0.1"])
    foreign = Issued(outside / "l.crt", outside / "l.key")
    shutil.copy(tls.cert_file, foreign.cert_file)
    shutil.copy(tls.key_file, foreign.key_file)
    escape = Path(str(node.dir) + "/../" + outside.name + "/l.key")
    link = node.dir / "link.key"
    link.symlink_to(foreign.key_file)

    def code(cert: Path, key: Path) -> tuple[str, str]:
        doc = json.loads(http_doc(node, port, echo))
        doc["spec"]["listeners"][0].update(
            protocol="HTTPS", tls={"certificate_file": str(cert), "private_key_file": str(key)}
        )
        result = apply(plane(), json.dumps(doc).encode(), 1)
        assert result.status == NACK
        assert len(result.errors) == 1, "one error per path"
        return result.errors[0].code, result.errors[0].pointer

    key = "/spec/listeners/0/tls/private_key_file"
    assert code(tls.cert_file, foreign.key_file) == ("PATH_NOT_ALLOWED", key)
    assert code(tls.cert_file, escape) == ("PATH_NOT_ALLOWED", key)
    assert code(tls.cert_file, link) == ("PATH_NOT_ALLOWED", key)
    assert code(tls.cert_file, node.key_file) == ("PATH_NOT_ALLOWED", key)
    assert code(tls.cert_file, node.cache_dir / "listener.key") == ("PATH_NOT_ALLOWED", key)
    assert not accepts(port)


def test_a_first_prepare_held_by_a_fifo_times_out_then_is_busy_then_acks(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    plane().hello()
    fifo = node.dir / "held-ca.pem"
    os.mkfifo(fifo, 0o600)
    tls = {"enabled": True, "server_name": "echo.internal", "ca_file": str(fifo)}
    port = free_port()
    data = json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address, tls=tls)])).encode()
    started = time.monotonic()
    first = apply(plane(), data, 1)
    assert (first.status, first.errors[0].code) == (NACK, "PREPARE_TIMEOUT")
    assert 29 <= time.monotonic() - started < 40
    busy = apply(plane(), data, 2)
    assert (busy.status, busy.errors[0].code) == (NACK, "RELOAD_BUSY")
    # Daemon: with the held prepare gone, `open()` on a FIFO nobody reads would block for ever.
    writer = threading.Thread(target=lambda: fifo.write_bytes(ca.ca_file.read_bytes()), daemon=True)
    writer.start()
    writer.join(10)
    fifo.unlink()
    shutil.copy(ca.ca_file, fifo)
    # The held prepare finishes and drops its probes on its own time: `RELOAD_BUSY` is temporary
    # (spec §10.5), so resend until the ACK, within a bound.
    deadline = time.monotonic() + 30
    generation = 3
    while True:
        released = apply(plane(), data, generation)
        if released.status == ACK:
            break
        assert (released.status, released.errors[0].code) == (NACK, "RELOAD_BUSY"), released
        assert time.monotonic() < deadline, "the held prepare did not finish within 30 s of the release"
        time.sleep(0.5)


def key_needles(*keys: Path) -> dict[str, bytes]:
    """Every base64 line of each PEM private key body (a key embedded anywhere, wrapped or JSON
    escaped, still shows its lines)."""
    return {
        f"{key.name}:{n}": line
        for key in keys
        for n, line in enumerate(key.read_bytes().splitlines()[1:-1])
        if len(line) >= 32
    }


def leaks(directory: Path, needles: dict[str, bytes]) -> set[str]:
    """The needles found in any file of `directory`, searched in the raw bytes and, for a cache
    file, in its decoded `payload_base64` too (the document is stored base64-wrapped, so a key or a
    secret inside it is invisible to a raw search)."""
    found: set[str] = set()
    for path in directory.iterdir():
        if not path.is_file():
            continue
        haystacks = [path.read_bytes()]
        try:
            haystacks.append(base64.b64decode(managed_cache.read(path)["payload_base64"]))
        except (AssertionError, KeyError, ValueError):
            pass  # not a cache file (a `.rejected` copy, say): the raw search covers it
        found |= {name for name, needle in needles.items() if any(needle in data for data in haystacks)}
    return found


def test_the_cache_directory_never_holds_keys_or_secrets(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, tmp_path: Path
) -> None:
    """Spec §16.3 and NFR-08: the cache (every file, the decoded document included) and the node's
    stderr hold neither a private key nor the canary. The scan proves it can fail: the same scan
    finds a key line and the canary planted in a copy of the cache."""
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    tls = ca.issue("listener", ["127.0.0.1"])
    data = https_doc(node, free_port(), echo, tls)
    served_and_cached(node, plane, data)
    secret = pb.SecretMaterial(secret_id="s", version="1", media_type="text/plain", value=CANARY.encode())
    refused = apply(plane(), data, 4, secrets=(secret,))
    assert refused.errors[0].code == "SECRETS_UNSUPPORTED"
    node.stop()
    stored = managed_cache.read(node.cache_dir / managed_cache.SNAPSHOT)
    assert stored["revision"]["generation"] == 3, "the refused snapshot touched the cache"
    assert base64.b64decode(stored["payload_base64"]) == data, "the cache holds the published document"
    assert stored["deployment_set_id"] == SET_ID
    needles = {**key_needles(tls.key_file, node.key_file), "canary": CANARY.encode()}
    assert len(needles) >= 3, "the keys' base64 lines were not read"
    assert leaks(node.cache_dir, needles) == set(), "a key or the canary is in the cache"
    stderr = node.log_path.read_bytes()
    assert [name for name, needle in needles.items() if needle in stderr] == [], "a key or the canary is in stderr"
    # The scan can fail: plant both in a copy of the cache, inside the document.
    planted = tmp_path / "planted"
    shutil.copytree(node.cache_dir, planted)
    body = dict(stored)
    document_with_secrets = json.loads(data)
    document_with_secrets["leak"] = [CANARY, tls.key_file.read_text()]
    body["payload_base64"] = base64.b64encode(json.dumps(document_with_secrets).encode()).decode()
    managed_cache.write(planted / managed_cache.SNAPSHOT, body)
    planted_names = {name for name in needles if name.startswith(tls.key_file.name)} | {"canary"}
    assert leaks(planted, needles) == planted_names, "the scan cannot see a key or the canary inside the document"
