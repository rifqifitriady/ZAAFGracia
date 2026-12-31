"""End-to-end harness for C2 (spec §11): the real control plane and real managed nodes.

- PostgreSQL 17 from `initdb` (or `GATEWAY_CONTROL_TEST_DSN`) and the fake OIDC issuer, reused
  from `python/control-plane/tests` (`pgcluster.py`, `oidc_issuer.py`, `fake_node.py`).
- `ControlPlane`: `gateway-control migrate`, `serve` (Admin API) and `distributor` as processes.
- `ManagedNode`: `gatewayd serve --managed` with a node certificate from the test CA.

Imported by the managed-mode files (`test_distribution.py`, `test_fencing.py`, `test_rollout.py`,
`test_cp_outage.py`, `test_cp_outage_30min.py`, `test_secret_bootstrap.py`, `test_secret_bundle.py`, `test_api_key.py`,
`test_credential_redaction.py`, `test_client_cert_managed.py`), which run in the
control-plane venv (control-plane.yml); rust.yml and package.yml ignore them.

When a test fails, `keep_logs_on_failure` copies the logs of every process the harness started for
it (node stderr, Admin API and distributor stderr) to `$ZAAF_E2E_LOGS/<test>/` (default
`target/e2e-logs`); control-plane.yml uploads that directory as an artifact.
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
import pytest

from conftest import REPO, admin_request, gatewayd_bin
from pki import Issued, TestCa
from upstreams import free_port

sys.path.append(str(REPO / "python" / "control-plane" / "tests"))

from oidc_issuer import AUDIENCE, FakeIssuer, SigningKey  # noqa: E402
from pgcluster import PgServer, create_database, drop_database  # noqa: E402

GATEWAY_CONTROL = [sys.executable, "-m", "gateway_control"]
ADMIN_GROUP = "gc-admins"


# Log files of the processes started for the running test: (label, path).
_LOGS: list[tuple[str, Path]] = []


def keep_log(label: str, path: Path) -> None:
    _LOGS.append((label, path))


@pytest.fixture(autouse=True)
def keep_logs_on_failure(request: pytest.FixtureRequest) -> Any:
    """Autouse in the files that import it. Torn down last, after the processes stopped; the call
    report is logged by then, so a failure in setup or in the test shows in `testsfailed`."""
    _LOGS.clear()
    failed = request.session.testsfailed
    yield
    if request.session.testsfailed > failed:
        target = Path(os.environ.get("ZAAF_E2E_LOGS", REPO / "target" / "e2e-logs"))
        target = target / "".join(c if c.isalnum() or c in "-_." else "_" for c in request.node.nodeid)
        target.mkdir(parents=True, exist_ok=True)
        for n, (label, path) in enumerate(_LOGS):
            if path.exists():
                shutil.copyfile(path, target / f"{n:02d}-{label}.log")
    _LOGS.clear()


def json_lines(text: str) -> list[dict[str, Any]]:
    """The complete JSON lines of a log another process is still writing: a last line without its
    newline may be half-written and is left for the next read."""
    lines = text.split("\n")[:-1]
    return [json.loads(line) for line in lines if line.startswith("{")]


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
        self.api: subprocess.Popen[bytes] | None = None
        self.distributor: subprocess.Popen[bytes] | None = None
        self.http: httpx.Client | None = None
        self.issuer: FakeIssuer | None = None
        keep_log("api", workdir / "api.stderr")
        keep_log("distributor", workdir / "distributor.stderr")
        self.database = create_database(pg, "template0")
        try:
            self._start(ca)
        except BaseException:
            self.stop()  # what started so far; the fixture never yields
            raise

    def _start(self, ca: TestCa) -> None:
        self.dsn = self.pg.dsn(self.database)
        self.key = SigningKey("rsa-1")
        self.issuer = issuer = FakeIssuer(ca, [self.key])
        server = ca.issue("distributor", ["127.0.0.1"])
        server.key_file.chmod(0o600)
        dsn_file = self.workdir / "dsn"
        dsn_file.write_text(self.dsn)
        dsn_file.chmod(0o600)
        kek = self.workdir / "kek.key"
        kek.write_bytes(os.urandom(32))
        kek.chmod(0o600)
        self.api_port = free_port()
        self.config = self.workdir / "control-plane.json"
        self.settings: dict[str, Any] = {
            "listen": {"address": f"127.0.0.1:{self.api_port}"},
            "database": {"dsn_file": str(dsn_file)},
            "gatewayd": {"binary": str(gatewayd_bin())},
            "oidc": {"issuer": issuer.issuer, "audience": AUDIENCE, "role_claim": ["groups"], "ca_file": str(issuer.ca_file)},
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
            "secrets": {"keks": {"kek-e2e": str(kek)}, "active": "kek-e2e"},
        }
        self.config.write_text(json.dumps(self.settings))
        self.port = 0
        subprocess.run([*GATEWAY_CONTROL, "migrate", "--config", str(self.config)], check=True, capture_output=True, timeout=60)
        self.api = self._spawn("serve", "api.stderr")
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.api_port}", timeout=30)
        wait_for(self._api_ready, 30, "the Admin API")
        self.headers = {"Authorization": f"Bearer {issuer.token(self.key, 'root', groups=[ADMIN_GROUP])}"}
        self.start_distributor()

    def _spawn(self, command: str, log: str) -> subprocess.Popen[bytes]:
        with open(self.workdir / log, "ab") as stderr:
            return subprocess.Popen([*GATEWAY_CONTROL, command, "--config", str(self.config)], stderr=stderr)

    def _api_ready(self) -> bool:
        assert self.http is not None
        try:
            return self.http.get("/health/ready").status_code == 200
        except httpx.HTTPError:
            return False

    def distributor_log(self) -> str:
        return (self.workdir / "distributor.stderr").read_text()

    def distributor_events(self, name: str) -> list[dict[str, Any]]:
        return [line for line in json_lines(self.distributor_log()) if line.get("event") == name]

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

    def start_api(self) -> None:
        """The Admin API again after `halt()`, on the same port."""
        self.api = self._spawn("serve", "api.stderr")
        wait_for(self._api_ready, 30, "the Admin API")

    def halt(self) -> None:
        """The control plane goes down: the distributor and the Admin API stop (SIGTERM). The
        database stays; nodes never talk to it."""
        for process in (self.distributor, self.api):
            if process is not None and process.poll() is None:
                process.send_signal(signal.SIGTERM)
                process.wait(10)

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
                    process.wait(10)
        if self.http is not None:
            self.http.close()
        if self.issuer is not None:
            self.issuer.stop()
        drop_database(self.pg, self.database)

    # --- Admin API ------------------------------------------------------------------------------

    def call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        assert self.http is not None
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

    def __init__(
        self,
        ca: TestCa,
        node_id: str,
        endpoint_port: int,
        *,
        issued: Issued | None = None,
        startup_wait: int | None = 2,
        bootstrap: dict[str, Any] | None = None,
        env: dict[str, str] | None = None,
        start: bool = True,
    ) -> None:
        """C3 defaults (spec §16): a private 0700 cache directory, `startup_wait_seconds: 2`
        (`None`: the default 15 s), a readiness endpoint on a free loopback port, and the node and
        test-CA directories and the repository's `plugins/` as allowed roots. `bootstrap` entries replace
        whole top-level sections (an overridden `files` or `health` loses the defaults; `cache` must keep
        `directory` or set `enabled: false`, else ValueError); `env`
        is added to the process environment (`SSL_CERT_FILE` for a JWKS server, for example)."""
        self.ca = ca
        self.env = env or {}
        self.node_id = node_id
        self.dir = private_dir("zgn-")
        self.cert_file, self.key_file = self.dir / "node.crt", self.dir / "node.key"
        self.install(issued or ca.issue_client(f"{node_id}-{time.monotonic_ns()}", [f"zaaf://node/{node_id}"]))
        self.socket = str(self.dir / "admin.sock")
        self.cache_dir = self.dir / "cache"
        self.health_address = f"127.0.0.1:{free_port()}"
        cache: dict[str, Any] = {"directory": str(self.cache_dir)}
        if startup_wait is not None:
            cache["startup_wait_seconds"] = startup_wait
        doc: dict[str, Any] = {
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": {"endpoint": f"https://127.0.0.1:{endpoint_port}"},
            "identity": {"certificate_file": str(self.cert_file), "private_key_file": str(self.key_file), "ca_file": str(ca.ca_file)},
            "admin": {"socket_path": self.socket},
            "telemetry": {"metrics_address": "127.0.0.1:0"},
            "cache": cache,
            "files": {"allowed_roots": [str(self.dir), str(ca.directory), str(REPO / "plugins")]},
            "health": {"address": self.health_address},
        }
        doc.update(bootstrap or {})
        self._check_cache(doc)
        self.bootstrap = self.dir / "bootstrap.json"
        self.bootstrap.write_text(json.dumps(doc))
        self.log_path = self.dir / "gatewayd.stderr"
        keep_log(f"node-{node_id}", self.log_path)
        if start:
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
            self.proc = subprocess.Popen(
                [str(gatewayd_bin()), "serve", "--managed", str(self.bootstrap)],
                stderr=stderr,
                env={**os.environ, **self.env},
            )
        try:
            wait_for(lambda: self.request("GET", "/health/live")[0] == 200, 30, "the admin socket")
        except BaseException:
            self.proc.kill()  # never orphan a node whose start failed
            self.proc.wait(10)
            raise

    def request(self, method: str, path: str) -> tuple[int, dict[str, Any]]:
        try:
            return admin_request(self.socket, method, path, timeout=10)
        except OSError:
            return 0, {}

    def status(self) -> dict[str, Any]:
        return self.request("GET", "/v1/status")[1]

    def managed(self) -> dict[str, Any]:
        return self.status().get("managed") or {}

    def ready(self) -> tuple[int, dict[str, Any]]:
        """`GET /health/ready` on the plain-HTTP readiness endpoint (C3 spec §10.7)."""
        try:
            response = httpx.get(f"http://{self.health_address}/health/ready", timeout=5)
        except httpx.HTTPError:
            return 0, {}
        return response.status_code, response.json()

    @staticmethod
    def _check_cache(doc: dict[str, Any]) -> None:
        """A `cache` section without `directory` would fall back to `/var/lib/gateway/managed`
        (exit 1 on a runner without it, a shared real path on a machine that has it): a test
        that replaces the section sets `directory` or deliberately turns the cache off."""
        cache = doc.get("cache") or {}
        if "directory" not in cache and cache.get("enabled") is not False:
            raise ValueError("a bootstrap `cache` section needs `directory`, or `enabled: false` for no cache")

    def edit_bootstrap(self, change: Callable[[dict[str, Any]], None]) -> None:
        doc = json.loads(self.bootstrap.read_text())
        change(doc)
        self._check_cache(doc)
        self.bootstrap.write_text(json.dumps(doc))

    def lines(self) -> list[dict[str, Any]]:
        return json_lines(self.log_path.read_text())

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
