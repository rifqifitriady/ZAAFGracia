"""Nodes for the console's real-stack tests: scripted gRPC nodes (the control plane's `FakeNode`) and one real
`gatewayd serve --managed` process. A trimmed copy of what `tests/integration/control_plane.py` does for the distribution suites:
that module imports pytest fixtures and a `pki` module that clashes with ours, so it is not imported here.

One document has one listener port, so a document can feed at most one real node; the other nodes of a test are scripted.
"""

from __future__ import annotations

import json
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from real_stack import REPO_ROOT, RealStack, free_port, gatewayd_binary, variant  # first: it puts the control plane's tests on sys.path

from fake_node import FakeNode, apply_result, hello  # noqa: E402, I001
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb  # noqa: E402


def wait_for(condition: Callable[[], Any], timeout: float, what: str) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(0.1)


def register_node(stack: RealStack, node_id: str, set_id: str, *, canary: bool) -> None:
    """Registers a node identity (global admin only). A registered canary node is what makes a publish open a canary."""
    response = stack.call("POST", "/node-identities", "root", json={"node_id": node_id, "set_id": set_id, "canary": canary})
    assert response.status_code == 201, response.text


def rollout_of(stack: RealStack, set_id: str, rollout_id: str) -> dict[str, Any]:
    response = stack.call("GET", f"/deployment-sets/{set_id}/rollouts/{rollout_id}", "root")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def scripted_node(stack: RealStack, node_id: str) -> FakeNode:
    """Connects a scripted node (it says Hello and then does what the test sends)."""
    assert stack.ca is not None, "start the stack with a CA to get a distributor"
    cert = stack.ca.issue_client(f"{node_id}-{time.monotonic_ns()}", [f"zaaf://node/{node_id}"])
    return FakeNode(stack.distributor_port, stack.ca.ca_file, cert.cert_file, cert.key_file, hello(node_id))


def ack(node: FakeNode, node_id: str, snapshot: pb.Snapshot) -> None:
    node.send(apply_result(node_id, snapshot))


def nack(node: FakeNode, node_id: str, snapshot: pb.Snapshot, *, code: str, pointer: str) -> None:
    node.send(apply_result(node_id, snapshot, ack=False, errors=(pb.ApplyError(code=code, pointer=pointer, message="refused by the test node"),)))


class RealNode:
    """`gatewayd serve --managed` with a node certificate from the test CA, in a private 0700 directory under /tmp (the admin
    socket path must be short)."""

    def __init__(self, stack: RealStack, node_id: str) -> None:
        assert stack.ca is not None
        self.node_id = node_id
        self.proc: subprocess.Popen[bytes] | None = None
        self.dir = Path(tempfile.mkdtemp(prefix="zgn-", dir="/tmp"))
        self.log_path = self.dir / "gatewayd.stderr"
        try:
            self._start(stack)
        except BaseException as error:  # the directory holds the node's private key: it never outlives a failed start
            tail = self.log_path.read_text()[-3000:] if self.log_path.exists() else ""
            self.stop()
            if tail:
                error.add_note(f"the node's stderr:\n{tail}")
            raise

    def _start(self, stack: RealStack) -> None:
        assert stack.ca is not None
        self.dir.chmod(0o700)
        cert = stack.ca.issue_client(f"{self.node_id}-real-{time.monotonic_ns()}", [f"zaaf://node/{self.node_id}"])
        self.cert_file, self.key_file = self.dir / "node.crt", self.dir / "node.key"
        shutil.copyfile(cert.cert_file, self.cert_file)
        shutil.copyfile(cert.key_file, self.key_file)
        self.key_file.chmod(0o600)
        self.socket = str(self.dir / "admin.sock")
        self.listener_port = free_port()
        (self.dir / "cache").mkdir(mode=0o700)  # the node refuses a cache directory with group or other bits
        bootstrap = {
            "apiVersion": "gateway.example.org/v1alpha1", "kind": "ManagedBootstrap",
            "control_plane": {"endpoint": f"https://127.0.0.1:{stack.distributor_port}"},
            "identity": {"certificate_file": str(self.cert_file), "private_key_file": str(self.key_file), "ca_file": str(stack.ca.ca_file)},
            "admin": {"socket_path": self.socket},
            "telemetry": {"metrics_address": "127.0.0.1:0"},
            "cache": {"directory": str(self.dir / "cache"), "startup_wait_seconds": 2},
            "files": {"allowed_roots": [str(self.dir), str(stack.ca.directory), str(REPO_ROOT / "plugins")]},
            "health": {"address": f"127.0.0.1:{free_port()}"},
        }
        (self.dir / "bootstrap.json").write_text(json.dumps(bootstrap))
        with open(self.log_path, "ab") as stderr:
            self.proc = subprocess.Popen([str(gatewayd_binary()), "serve", "--managed", str(self.dir / "bootstrap.json")], stderr=stderr)
        wait_for(lambda: self.proc.poll() is not None or self.admin("/health/live")[0] == 200, 30, "the node's admin socket")
        assert self.proc.poll() is None, f"the node exited with status {self.proc.returncode}"

    def admin(self, path: str) -> tuple[int, Any]:
        """A GET on the admin socket (plain HTTP/1.1 over a Unix socket); (0, None) when the socket is not there yet."""
        request = f"GET {path} HTTP/1.1\r\nhost: gatewayd\r\ncontent-length: 0\r\nconnection: close\r\n\r\n".encode()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(10)
                sock.connect(self.socket)
                sock.sendall(request)
                chunks = []
                while chunk := sock.recv(65536):
                    chunks.append(chunk)
            head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
            return int(head.split(b" ", 2)[1]), json.loads(body) if body else None
        except (OSError, ValueError, IndexError):
            return 0, None

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)
        shutil.rmtree(self.dir, ignore_errors=True)


def node_document(node: RealNode, n: int) -> dict[str, Any]:
    """The example configuration with the node's own listener port, admin socket and metrics address. The bootstrap owns the
    last two, so the document carries the same values and the node logs no warning."""
    document = variant(n)
    spec = document["spec"]
    spec["listeners"][0]["address"] = f"127.0.0.1:{node.listener_port}"
    spec["admin"]["socket_path"] = node.socket
    spec["telemetry"]["metrics_address"] = "127.0.0.1:0"
    return document
