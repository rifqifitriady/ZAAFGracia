"""Fixtures that run the real `gatewayd serve` binary against local upstreams."""

from __future__ import annotations

import atexit
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
import pytest

from pki import TestCa
from stream_upstreams import GrpcUpstream, WebSocketUpstream
from upstreams import EchoServer, H2cServer, ResetServer, free_port

REPO = Path(__file__).resolve().parents[2]


# Stream tests: a gap between reads longer than upstream_header_ms must
# survive on a stream, and a stream silent for longer than stream_idle_ms
# must end.
STREAM_TIMEOUTS = {"upstream_header_ms": 500, "stream_idle_ms": 2500}


_PRIVATE_DIRS: list[str] = []


@atexit.register
def _remove_private_dirs() -> None:
    for path in _PRIVATE_DIRS:
        shutil.rmtree(path, ignore_errors=True)


def admin_socket_path() -> str:
    """A fresh admin socket path in a private (0700) directory under /tmp.
    Short on purpose: Unix socket paths are limited to about 104 bytes, and
    pytest's tmp_path is often longer. The admin socket refuses a
    world-writable parent directory, so /tmp itself cannot be used."""
    directory = tempfile.mkdtemp(prefix="zaaf-", dir="/tmp")
    _PRIVATE_DIRS.append(directory)
    return f"{directory}/admin.sock"


# Port 0: the gateway picks a free port itself and reports the bound address,
# so no test reserves a port by binding and closing it (another process could
# take it in between).
METRICS_ADDRESS = "127.0.0.1:0"


def gatewayd_bin() -> Path:
    path = Path(os.environ.get("GATEWAYD_BIN", REPO / "target" / "release" / "gatewayd"))
    if not path.exists():
        pytest.fail(f"{path} not found; run `cargo build --release --locked -p gatewayd` first")
    return path


def make_config(
    port: int,
    backends: list[dict],
    *,
    http2: bool = False,
    limits: dict | None = None,
    timeouts: dict | None = None,
    telemetry: dict | None = None,
    route_total_timeout_ms: int | None = None,
    route_backends: list[tuple[str, int]] | None = None,
    tls: dict | None = None,
    path_prefix: str = "/api",
) -> dict:
    """A servable config: one listener, one route for `path_prefix` on host
    api.localhost. `tls` (certificate_file, private_key_file) makes the
    listener HTTPS."""
    listener = {"id": "http", "address": f"127.0.0.1:{port}", "protocol": "HTTP", "http2": http2}
    if tls:
        listener.update(protocol="HTTPS", tls=tls)
    return {
        "apiVersion": "gateway.example.org/v1alpha1",
        "kind": "GatewayConfig",
        "metadata": {"name": "e2e"},
        "spec": {
            "listeners": [listener],
            "admin": {"socket_path": admin_socket_path()},
            "telemetry": {"metrics_address": METRICS_ADDRESS, "log_level": "info", **(telemetry or {})},
            "limits": {"max_in_flight": 64, "max_header_bytes": 32768, "max_body_bytes": 1048576, **(limits or {})},
            "timeouts": {"connect_ms": 500, "upstream_header_ms": 3000, "idle_ms": 60000, "total_ms": 0, **(timeouts or {})},
            "backends": backends,
            "routes": [
                {
                    "id": "api",
                    "listener_id": "http",
                    "hostnames": ["api.localhost"],
                    "matches": [{"path": {"type": "PathPrefix", "value": path_prefix}, "methods": ["GET", "HEAD", "POST", "PUT"]}],
                    "action": {
                        "type": "forward",
                        "backend_refs": [
                            {"backend_id": b, "weight": w}
                            for b, w in (route_backends or [(backends[0]["id"], 1)])
                        ],
                    },
                    "policy_ids": [],
                    "plugin_ids": [],
                    **({"total_timeout_ms": route_total_timeout_ms} if route_total_timeout_ms is not None else {}),
                }
            ],
            "policies": [],
            "plugins": [],
        },
    }


def backend(backend_id: str, *addresses: str, protocol: str = "HTTP1", tls: dict | None = None) -> dict:
    """`tls` is the backend's `tls` object; plaintext when omitted."""
    return {
        "id": backend_id,
        "protocol": protocol,
        "load_balancing": "round_robin",
        "endpoints": [{"address": a, "weight": 1} for a in addresses],
        "tls": tls or {"enabled": False},
    }


def admin_request(socket_path: str, method: str, path: str, raw: bytes | None = None, timeout: float = 40) -> tuple[int, dict]:
    """One HTTP/1.1 request over the admin Unix socket. `raw` replaces the
    whole request (for malformed-input tests). Returns (status, JSON body)."""
    import socket as _socket

    request = raw or f"{method} {path} HTTP/1.1\r\nhost: gatewayd\r\ncontent-length: 0\r\nconnection: close\r\n\r\n".encode()
    with _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(socket_path)
        sock.sendall(request)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        return 0, {}
    head, _, body = data.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, json.loads(body) if body else {}


class Gateway:
    def __init__(self, config: dict, workdir: Path, env: dict[str, str] | None = None):
        listener = config["spec"]["listeners"][0]
        self.port = int(listener["address"].rsplit(":", 1)[1])
        scheme = "https" if listener["protocol"] == "HTTPS" else "http"
        self.url = f"{scheme}://127.0.0.1:{self.port}"
        config_path = workdir / "gateway.json"
        config_path.write_text(json.dumps(config))
        self.config_path = config_path
        self.admin_socket = config["spec"]["admin"]["socket_path"]
        self.log_path = workdir / "gatewayd.stderr"
        self._log = open(self.log_path, "wb")
        # stdout is kept too, only to explain a failed start (serve writes
        # nothing there in text mode).
        self._stdout_path = workdir / "gatewayd.stdout"
        self._stdout = open(self._stdout_path, "wb")
        self.proc = subprocess.Popen(
            [str(gatewayd_bin()), "serve", "--config", str(config_path)],
            stdout=self._stdout,
            stderr=self._log,
            env={**os.environ, **(env or {})},
        )
        # Wait for serve's own readiness line, not for a TCP connect: the
        # startup probe sockets also accept connections. stderr goes to a file,
        # so nothing needs draining.
        # A constructor that raises returns no object, so nobody could stop a process that is still running.
        try:
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(self._startup_failure("gatewayd exited early"))
                if '"event":"ready"' in self.log_path.read_text():
                    starting = self.event("starting")
                    self.metrics_url = f"http://{starting['metrics_address']}/metrics"
                    return
                time.sleep(0.05)
            raise RuntimeError(self._startup_failure("gatewayd was not ready within 40s"))
        except BaseException:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait()
            self._log.close()
            self._stdout.close()
            raise

    def _startup_failure(self, what: str) -> str:
        """`what`, the process state (still running, its exit code, or the
        signal that ended it), then its stderr and any stdout."""
        code = self.proc.poll()
        if code is None:
            state = "still running"
        elif code < 0:
            try:
                state = f"killed by {signal.Signals(-code).name}"
            except ValueError:
                state = f"killed by signal {-code}"
        else:
            state = f"exit code {code}"
        message = f"{what} (pid {self.proc.pid}, {state}):\n{self.log_path.read_text()}"
        stdout = self._stdout_path.read_text()
        if stdout:
            message += f"\nstdout:\n{stdout}"
        return message

    def write_config(self, config: dict) -> None:
        """Replaces the configuration file in place (for a reload). The admin
        socket path stays the same, since changing it needs a restart."""
        config["spec"]["admin"]["socket_path"] = self.admin_socket
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(config))
        os.replace(tmp, self.config_path)

    def admin(self, method: str, path: str, raw: bytes | None = None) -> tuple[int, dict]:
        return admin_request(self.admin_socket, method, path, raw)

    def lines(self) -> list[dict]:
        return [json.loads(line) for line in self.log_path.read_text().splitlines() if line.startswith("{")]

    def event(self, name: str) -> dict:
        return next(line for line in self.lines() if line.get("event") == name)

    def metrics(self) -> str:
        """One scrape of the gateway's /metrics endpoint."""
        return httpx.get(self.metrics_url, timeout=10).text

    def _access_lines(self) -> list[dict]:
        lines = [json.loads(line) for line in self.log_path.read_text().splitlines() if line.startswith("{")]
        return [line for line in lines if "request_id" in line]

    def access_log(self, until=None, timeout: float = 20.0) -> list[dict]:
        """Access-log entries once `until(entries)` holds (default: at least
        one entry). The log is written by a background thread, so poll for
        the expected line instead of sleeping a fixed time; on timeout the
        entries seen so far are returned and the caller's assertion fails."""
        until = until or (lambda entries: len(entries) >= 1)
        deadline = time.monotonic() + timeout
        while True:
            entries = self._access_lines()
            if until(entries) or time.monotonic() >= deadline:
                return entries
            time.sleep(0.05)

    def stop(self) -> None:
        # SIGINT is Pingora's fast shutdown; SIGTERM waits for the grace period.
        self.proc.send_signal(signal.SIGINT)
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self._log.close()
        self._stdout.close()


@pytest.fixture
def start_gateway(tmp_path):
    started: list[Gateway] = []

    def start(config: dict, env: dict[str, str] | None = None) -> Gateway:
        gw = Gateway(config, tmp_path, env)
        started.append(gw)
        return gw

    yield start
    for gw in started:
        gw.stop()


@pytest.fixture
def echo():
    servers: list[EchoServer] = []

    def make(name: str = "echo-a", quiet: bool = False, tls: tuple[Path, Path] | None = None) -> EchoServer:
        server = EchoServer(name, quiet=quiet, tls=tls)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


@pytest.fixture
def reset_server():
    server = ResetServer()
    yield server
    server.close()


@pytest.fixture
def h2c_server():
    server = H2cServer("h2-a")
    yield server
    server.close()


@pytest.fixture
def port() -> int:
    return free_port()


@pytest.fixture
def ca(tmp_path) -> TestCa:
    return TestCa(tmp_path)


@pytest.fixture
def grpc_upstream():
    servers: list[GrpcUpstream] = []

    def make(**kwargs) -> GrpcUpstream:
        server = GrpcUpstream(**kwargs)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


@pytest.fixture
def ws_upstream():
    server = WebSocketUpstream()
    yield server
    server.close()
