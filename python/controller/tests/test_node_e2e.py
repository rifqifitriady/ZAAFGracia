"""The controller and a real `gatewayd serve --managed` node: snapshot, ACK, status, an empty route table, a TLS certificate
from a Secret and the source check (K1 design 5, 9, 12 and 17)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fake_kube import FakeKube
from pki import Pki
from test_controller import http_get, until
from test_failure_modes import GATEWAYS, NS, https_listener, raw_gateway
from test_service import SET, cluster, programmed, replica
from test_tls_secrets import secret as tls_secret
from tls_material import make_ca, server_pair

SECRETS = "/api/v1/secrets"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Node:
    """`gatewayd serve --managed` with a bootstrap in a short private directory (a Unix socket path is short)."""

    def __init__(self, pki: Pki, gatewayd: str, node_id: str, endpoint_port: int, *, source: str | None = "kubernetes") -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="zgk-"))
        self.dir.chmod(0o700)
        cert, key = pki.issue(f"node-{node_id}", uri=f"zaaf://node/{node_id}")
        self.cert, self.key = self.dir / "node.crt", self.dir / "node.key"
        self.cert.write_bytes(cert.read_bytes())
        self.key.write_bytes(key.read_bytes())
        self.key.chmod(0o600)
        self.socket = str(self.dir / "admin.sock")
        self.health = f"127.0.0.1:{free_port()}"
        document: dict[str, Any] = {
            "apiVersion": "gateway.example.org/v1alpha1", "kind": "ManagedBootstrap",
            "control_plane": {"endpoint": f"https://127.0.0.1:{endpoint_port}"},
            "identity": {"certificate_file": str(self.cert), "private_key_file": str(self.key), "ca_file": str(pki.ca_file)},
            "admin": {"socket_path": self.socket}, "telemetry": {"metrics_address": "127.0.0.1:0"},
            "cache": {"directory": str(self.dir / "cache"), "startup_wait_seconds": 1},
            "files": {"allowed_roots": [str(self.dir)]}, "health": {"address": self.health},
        }  # fmt: skip
        if source is not None:
            document["source"] = source
        self.bootstrap = self.dir / "bootstrap.json"
        self.bootstrap.write_text(json.dumps(document))
        self.bootstrap.chmod(0o600)
        shutil.copy(pki.ca_file, self.dir / "ca.pem")
        self.log = self.dir / "gatewayd.stderr"
        with open(self.log, "ab") as stderr:
            self.process = subprocess.Popen([gatewayd, "serve", "--managed", str(self.bootstrap)], stderr=stderr, env={**os.environ})

    def status(self) -> dict[str, Any]:
        request = b"GET /v1/status HTTP/1.1\r\nhost: gatewayd\r\ncontent-length: 0\r\nconnection: close\r\n\r\n"
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(5)
                sock.connect(self.socket)
                sock.sendall(request)
                data = b""
                while chunk := sock.recv(65536):
                    data += chunk
        except OSError:
            return {}
        _, _, body = data.partition(b"\r\n\r\n")
        return json.loads(body) if body else {}

    def events(self, name: str) -> list[dict[str, Any]]:
        lines = []
        for line in self.log.read_text().splitlines():
            try:
                lines.append(json.loads(line))
            except ValueError:
                continue
        return [line for line in lines if line.get("event") == name]

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGINT)
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(10)
        shutil.rmtree(self.dir, ignore_errors=True)


async def eventually(check: Callable[[], Any], what: str, timeout: float = 20.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def test_a_real_node_applies_the_snapshot_reports_its_source_and_answers_404_on_an_empty_table(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        port = free_port()
        node: Node | None = None
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin), listeners=[{"gateway_listener": "http", "address": f"127.0.0.1:{port}"}]) as run:
                await until(lambda: run.service.dist.installed(SET) is not None)
                node = Node(pki, str(gatewayd_bin), "public-dp-0", run.service.core.port)
                await until(lambda: programmed(fake) == ("True", "Programmed"), timeout=40)  # the node's own ACK, not a guess
                managed = (await eventually(node.status, "the admin status")).get("managed", {})
                assert managed["source"] == "kubernetes"
                assert managed["state"] == "active" and managed["active"]["snapshot_id"].startswith(f"{SET}/")
                status, _ = await http_get(port, "/anything")
                assert status == 404  # an empty route table: the listener is up and nothing matches
        finally:
            if node is not None:
                node.stop()
            await fake.stop()

    asyncio.run(scenario())


def test_the_listener_presents_the_certificate_that_was_in_the_secret(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        certs = tmp_path / "tls"
        cert_pem, key_pem = server_pair(certs, make_ca(certs, "secrets-ca"))
        fake.apply(SECRETS, tls_secret("public-tls", cert_pem, key_pem))
        fake.apply(GATEWAYS, raw_gateway("public", {"name": "http", "port": 80, "protocol": "HTTP"}, https_listener("public-tls")))
        http_port, https_port = free_port(), free_port()
        node: Node | None = None
        try:
            async with replica(
                fake, tmp_path, pki, str(gatewayd_bin), tls_secrets=["public-tls"],
                listeners=[{"gateway_listener": "http", "address": f"127.0.0.1:{http_port}"}, {"gateway_listener": "https", "address": f"127.0.0.1:{https_port}"}],
            ) as run:  # fmt: skip
                await until(lambda: run.service.dist.installed(SET) is not None and run.service.dist.installed(SET).pins)
                node = Node(pki, str(gatewayd_bin), "public-dp-0", run.service.core.port)
                await until(lambda: programmed(fake) == ("True", "Programmed"), timeout=40)
                context = ssl.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
                with socket.create_connection(("127.0.0.1", https_port), timeout=5) as raw, context.wrap_socket(raw, server_hostname="localhost") as tls:
                    presented = tls.getpeercert(binary_form=True)
                assert presented == ssl.PEM_cert_to_DER_cert(cert_pem.decode())
        finally:
            if node is not None:
                node.stop()
            await fake.stop()

    asyncio.run(scenario())


def test_a_node_that_expects_the_control_plane_refuses_the_controllers_snapshot_and_the_gateway_says_why(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        node: Node | None = None
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin)) as run:
                await until(lambda: run.service.dist.installed(SET) is not None)
                node = Node(pki, str(gatewayd_bin), "public-dp-0", run.service.core.port, source=None)  # the default source: control-plane
                nack = await eventually(lambda: run.service.dist.report(SET).nack, "the NACK", timeout=40)
                assert nack.permanent and nack.codes == ("SOURCE_KIND_MISMATCH",)
                assert programmed(fake) != ("True", "Programmed")
                assert node.status().get("managed", {}).get("source") == "control-plane"
        finally:
            if node is not None:
                node.stop()
            await fake.stop()

    asyncio.run(scenario())


def test_a_node_of_another_set_is_not_served(tmp_path: Path, gatewayd_bin: Path) -> None:
    async def scenario() -> None:
        fake, pki = await cluster(), Pki(tmp_path)
        node: Node | None = None
        try:
            async with replica(fake, tmp_path, pki, str(gatewayd_bin)) as run:
                await until(lambda: run.service.dist.installed(SET) is not None)
                node = Node(pki, str(gatewayd_bin), "stranger-0", run.service.core.port)  # no StatefulSet of any set has this name
                await eventually(lambda: [e for e in node.events("managed_disconnected") if "node_not_registered" in e.get("reason", "")], "the refusal of the stream")
                assert run.service.dist.report(SET).connected == 0
                assert programmed(fake) != ("True", "Programmed")
        finally:
            if node is not None:
                node.stop()
            await fake.stop()

    asyncio.run(scenario())
