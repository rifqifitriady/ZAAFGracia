"""End-to-end harness for C2 (spec §11): the real control plane and real managed nodes.

- PostgreSQL 17 from `initdb` (or `GATEWAY_CONTROL_TEST_DSN`) and the fake OIDC issuer, reused
  from `python/control-plane/tests` (`pgcluster.py`, `oidc_issuer.py`, `fake_node.py`).
- `ControlPlane`: `gateway-control migrate`, `serve` (Admin API) and `distributor` as processes.
- `ManagedNode`: `gatewayd serve --managed` with a node certificate from the test CA.

Imported only by `test_distribution.py` and `test_fencing.py`, which run in the control-plane
venv (control-plane.yml); rust.yml ignores both.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from conftest import REPO, admin_request, gatewayd_bin
from pki import Issued, TestCa
from upstreams import free_port

sys.path.append(str(REPO / "python" / "control-plane" / "tests"))

from oidc_issuer import AUDIENCE, FakeIssuer, SigningKey  # noqa: E402
from pgcluster import PgServer, create_database, drop_database  # noqa: E402

GATEWAY_CONTROL = [sys.executable, "-m", "gateway_control"]
ADMIN_GROUP = "gc-admins"


def wait_for(condition: Callable[[], Any], timeout: float, what: str) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(0.05)


_PRIVATE_DIRS: list[Path] = []


@atexit.register
def _remove_private_dirs() -> None:
    for path in _PRIVATE_DIRS:
        shutil.rmtree(path, ignore_errors=True)


def private_dir(prefix: str) -> Path:
    """A short 0700 directory under /tmp (Unix socket paths are short; the admin socket refuses a
    world-writable parent), removed when the test session ends."""
    path = Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))
    path.chmod(0o700)
    _PRIVATE_DIRS.append(path)
    return path


class ControlPlane:
    def __init__(self, pg: PgServer, workdir: Path, ca: TestCa) -> None:
        self.pg = pg
        self.workdir = workdir
        self.database = create_database(pg, "template0")
        self.dsn = pg.dsn(self.database)
        self.key = SigningKey("rsa-1")
        self.issuer = FakeIssuer(ca, [self.key])
        server = ca.issue("distributor", ["127.0.0.1"])
        server.key_file.chmod(0o600)
        dsn_file = workdir / "dsn"
        dsn_file.write_text(self.dsn)
        dsn_file.chmod(0o600)
        self.api_port = free_port()
        self.config = workdir / "control-plane.json"
        self.settings: dict[str, Any] = {
            "listen": {"address": f"127.0.0.1:{self.api_port}"},
            "database": {"dsn_file": str(dsn_file)},
            "gatewayd": {"binary": str(gatewayd_bin())},
            "oidc": {"issuer": self.issuer.issuer, "audience": AUDIENCE, "role_claim": ["groups"], "ca_file": str(self.issuer.ca_file)},
            "role_mapping": {"global": {ADMIN_GROUP: "admin"}},
            "distributor": {
                # Port 0 for the first start; `start_distributor` then pins the bound port, so a
                # restarted distributor is where the nodes' bootstraps point.
                "listen": {"address": "127.0.0.1:0"},
                "health_address": "127.0.0.1:0",
                "tls_cert_file": str(server.cert_file),
                "tls_key_file": str(server.key_file),
                "client_ca_file": str(ca.ca_file),
            },
        }
        self.config.write_text(json.dumps(self.settings))
        self.port = 0
        subprocess.run([*GATEWAY_CONTROL, "migrate", "--config", str(self.config)], check=True, capture_output=True, timeout=60)
        self.api = self._spawn("serve", "api.stderr")
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.api_port}", timeout=30)
        wait_for(self._api_ready, 30, "the Admin API")
        self.headers = {"Authorization": f"Bearer {self.issuer.token(self.key, 'root', groups=[ADMIN_GROUP])}"}
        self.distributor: subprocess.Popen[bytes] | None = None
        self.start_distributor()

    def _spawn(self, command: str, log: str) -> subprocess.Popen[bytes]:
        with open(self.workdir / log, "ab") as stderr:
            return subprocess.Popen([*GATEWAY_CONTROL, command, "--config", str(self.config)], stderr=stderr)

    def _api_ready(self) -> bool:
        try:
            return self.http.get("/health/ready").status_code == 200
        except httpx.HTTPError:
            return False

    def distributor_log(self) -> str:
        return (self.workdir / "distributor.stderr").read_text()

    def distributor_events(self, name: str) -> list[dict[str, Any]]:
        lines = [json.loads(line) for line in self.distributor_log().splitlines() if line.startswith("{")]
        return [line for line in lines if line.get("event") == name]

    def start_distributor(self) -> None:
        before = len(self.distributor_events("distributor_listening")) if (self.workdir / "distributor.stderr").exists() else 0
        self.distributor = self._spawn("distributor", "distributor.stderr")
        wait_for(lambda: len(self.distributor_events("distributor_listening")) > before, 30, "the distributor")
        port = int(self.distributor_events("distributor_listening")[-1]["port"])
        assert self.port in (0, port), f"the distributor moved from port {self.port} to {port}"
        if self.port == 0:
            self.port = port
            self.settings["distributor"]["listen"]["address"] = f"127.0.0.1:{port}"
            self.config.write_text(json.dumps(self.settings))

    def kill_distributor(self) -> None:
        assert self.distributor is not None
        self.distributor.kill()
        self.distributor.wait(10)

    def stop(self) -> None:
        for process in (self.distributor, self.api):
            if process is not None and process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(10)
                except subprocess.TimeoutExpired:
                    process.kill()
        self.http.close()
        self.issuer.stop()
        drop_database(self.pg, self.database)

    # --- Admin API ------------------------------------------------------------------------------

    def call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return self.http.request(method, f"/api/v1{path}", headers={**self.headers, **kwargs.pop("headers", {})}, **kwargs)

    def create_set(self, name: str) -> str:
        response = self.call("POST", "/deployment-sets", json={"name": name})
        assert response.status_code == 201, response.text
        return response.json()["id"]

    def register(self, node_id: str, set_id: str) -> None:
        response = self.call("POST", "/node-identities", json={"node_id": node_id, "set_id": set_id})
        assert response.status_code == 201, response.text

    def publish(self, set_id: str, document: dict[str, Any]) -> tuple[int, float]:
        """Draft, validate and publish `document`; returns (generation, monotonic time of the 201)."""
        draft = self.call("GET", f"/deployment-sets/{set_id}/draft").json()
        put = self.call("PUT", f"/deployment-sets/{set_id}/draft", json={"document": document}, headers={"If-Match": f'"{draft["version"]}"'})
        assert put.status_code == 200, put.text
        checked = self.call("POST", f"/deployment-sets/{set_id}/draft/validate")
        assert checked.status_code == 200 and checked.json()["valid"], checked.text
        generation = self.call("GET", f"/deployment-sets/{set_id}").json()["generation"]
        published = self.call(
            "POST", f"/deployment-sets/{set_id}/publish", json={"draft_version": put.json()["version"]}, headers={"If-Match": f'"{generation}"'}
        )
        assert published.status_code == 201, published.text
        return published.json()["generation"], time.monotonic()

    def nodes(self, set_id: str) -> dict[str, Any]:
        response = self.call("GET", f"/deployment-sets/{set_id}/nodes")
        assert response.status_code == 200, response.text
        return response.json()

    def node(self, set_id: str, node_id: str) -> dict[str, Any]:
        return next(item for item in self.nodes(set_id)["items"] if item["node_id"] == node_id)


class ManagedNode:
    """`gatewayd serve --managed`; the identity files live in the node's own directory so tests can
    rotate them by rename."""

    def __init__(self, ca: TestCa, node_id: str, endpoint_port: int, *, issued: Issued | None = None) -> None:
        self.ca = ca
        self.node_id = node_id
        self.dir = private_dir("zgn-")
        self.cert_file, self.key_file = self.dir / "node.crt", self.dir / "node.key"
        self.install(issued or ca.issue_client(f"{node_id}-{time.monotonic_ns()}", [f"zaaf://node/{node_id}"]))
        self.socket = str(self.dir / "admin.sock")
        self.bootstrap = self.dir / "bootstrap.json"
        self.bootstrap.write_text(json.dumps({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": {"endpoint": f"https://127.0.0.1:{endpoint_port}"},
            "identity": {"certificate_file": str(self.cert_file), "private_key_file": str(self.key_file), "ca_file": str(ca.ca_file)},
            "admin": {"socket_path": self.socket},
            "telemetry": {"metrics_address": "127.0.0.1:0"},
        }))
        self.log_path = self.dir / "gatewayd.stderr"
        self.start()

    def install(self, issued: Issued) -> None:
        """Replaces the identity files by rename, as an operator rotating them would."""
        for source, target in ((issued.cert_file, self.cert_file), (issued.key_file, self.key_file)):
            staged = target.with_suffix(".new")
            staged.write_bytes(source.read_bytes())
            staged.chmod(0o600)
            os.replace(staged, target)

    def start(self) -> None:
        with open(self.log_path, "ab") as stderr:
            self.proc = subprocess.Popen([str(gatewayd_bin()), "serve", "--managed", str(self.bootstrap)], stderr=stderr)
        wait_for(lambda: self.request("GET", "/health/live")[0] == 200, 30, "the admin socket")

    def request(self, method: str, path: str) -> tuple[int, dict[str, Any]]:
        try:
            return admin_request(self.socket, method, path, timeout=10)
        except OSError:
            return 0, {}

    def status(self) -> dict[str, Any]:
        return self.request("GET", "/v1/status")[1]

    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log_path.read_text().splitlines() if line.startswith("{")]

    def events(self, name: str) -> list[dict[str, Any]]:
        return [line for line in self.lines() if line.get("event") == name]

    def applied(self) -> list[dict[str, Any]]:
        return self.events("managed_apply")

    def metrics(self) -> str:
        started = self.events("managed_started")[-1]
        return httpx.get(f"http://{started['metrics_address']}/metrics", timeout=10).text

    def signal(self, signum: int) -> None:
        self.proc.send_signal(signum)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)  # Pingora's fast shutdown
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)

    def restart(self) -> None:
        self.stop()
        self.start()


def document(port: int, socket: str, backends: list[dict[str, Any]], **spec: Any) -> dict[str, Any]:
    """A servable native document for a managed node: one listener on `port`. The admin socket and
    metrics address are the node's (the bootstrap owns them; equal values log no warning)."""
    from conftest import make_config

    config = make_config(port, backends)
    config["spec"]["admin"]["socket_path"] = socket
    config["spec"].update(spec)
    return config
