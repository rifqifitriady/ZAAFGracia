"""Short soak for the v0.1 release (spec §1 Evidence: the 24 h soak is "not
measured"; this bounded run is the automated substitute).

Runs the release gatewayd against a local echo upstream at a fixed request
rate, samples the gateway's RSS and open file descriptors from /proc, and
fails on any non-200 answer, on RSS growth beyond the bound, or on a file
descriptor leak. Linux only. Writes a JSON report, and the gateway's stderr
(lifecycle events and the access log) to a file next to it.

Every failed request is recorded in the report: the status and error code or
the exception, the worker, the time since the start, whether its connection
was fresh or reused, and the gateway's access-log line for it.

The clients behave like real keep-alive HTTP clients: a GET that fails with a
connection error on a reused connection (the server may close an idle
connection just as the next request goes out) is sent once more on a new
connection and counted under `reconnects`, not as bad. A non-200 status is
never retried, and an error on a fresh connection is never retried.

Usage: python tests/performance/short_soak.py --binary target/release/gatewayd \
           --duration 600 --rate 200 --report soak.json
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
from upstreams import EchoServer, free_port  # noqa: E402

WARMUP_S = 30
SAMPLE_EVERY_S = 5
RSS_GROWTH_FACTOR = 1.25
RSS_GROWTH_SLACK_KIB = 8 * 1024
FD_GROWTH_MAX = 16
# Reconnects are a normal keep-alive race, but a gateway that drops its
# client connections often would hide behind them: fail above 0.1%.
RECONNECT_MAX_RATIO = 0.001
DETAILS_MAX = 50  # failures and reconnects kept in the report
MATCH_WINDOW_MS = 2000  # access-log match window for a failure without a request id


def config(port: int, upstream: str, state: Path) -> dict:
    return {
        "apiVersion": "gateway.example.org/v1alpha1",
        "kind": "GatewayConfig",
        "metadata": {"name": "short-soak"},
        "spec": {
            "listeners": [{"id": "http", "address": f"127.0.0.1:{port}", "protocol": "HTTP", "http2": False}],
            "admin": {"socket_path": str(state / "admin.sock")},
            "telemetry": {"metrics_address": "127.0.0.1:0", "log_level": "warn"},
            "limits": {"max_in_flight": 1024, "max_header_bytes": 32768, "max_body_bytes": 1048576},
            "timeouts": {"connect_ms": 1000, "upstream_header_ms": 5000, "idle_ms": 60000, "total_ms": 0},
            "backends": [
                {
                    "id": "echo",
                    "protocol": "HTTP1",
                    "load_balancing": "round_robin",
                    "endpoints": [{"address": upstream, "weight": 1}],
                    "tls": {"enabled": False},
                }
            ],
            "routes": [
                {
                    "id": "api",
                    "listener_id": "http",
                    "hostnames": ["api.localhost"],
                    "matches": [{"path": {"type": "PathPrefix", "value": "/api"}, "methods": ["GET"]}],
                    "action": {"type": "forward", "backend_refs": [{"backend_id": "echo", "weight": 1}]},
                    "policy_ids": [],
                    "plugin_ids": [],
                }
            ],
            "policies": [],
            "plugins": [],
        },
    }


def proc_sample(pid: int) -> tuple[int, int]:
    rss_kib = 0
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            rss_kib = int(line.split()[1])
    fds = len(os.listdir(f"/proc/{pid}/fd"))
    return rss_kib, fds


def wait_ready(proc: subprocess.Popen, log_path: Path, timeout: float = 40) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if b'"event":"ready"' in log_path.read_bytes():
            return
        if proc.poll() is not None:
            raise SystemExit(f"gatewayd exited early with {proc.returncode}; see {log_path}")
        time.sleep(0.05)
    raise SystemExit(f"gatewayd did not become ready; see {log_path}")


class Traffic:
    """Keep-alive GET workers and what they saw."""

    def __init__(self, port: int, workers: int, rate: int, duration: int):
        self.port = port
        self.workers = workers
        self.interval = workers / rate
        self.duration = duration
        self.lock = threading.Lock()
        self.ok = 0
        self.bad = 0
        self.reconnects = 0
        self.failures: list[dict] = []
        self.reconnect_details: list[dict] = []
        self.started = 0.0

    def _connect(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)

    def _get(self, conn: http.client.HTTPConnection) -> tuple[int, str | None, bytes]:
        conn.request("GET", "/api/soak", headers={"Host": "api.localhost"})
        response = conn.getresponse()
        body = response.read()
        return response.status, response.getheader("x-request-id"), body

    def _note(self, bucket: list[dict], entry: dict) -> None:
        if len(bucket) < DETAILS_MAX:
            bucket.append(entry)

    def _record_status(self, worker: int, at: float, reused: bool, status: int,
                       request_id: str | None, body: bytes) -> None:
        try:
            code = json.loads(body).get("code")
        except (ValueError, AttributeError):
            code = None
        self._note(self.failures, {
            "worker": worker,
            "t_s": round(at - self.started, 3),
            "ts_ms": int(at * 1000),
            "elapsed_ms": round((time.time() - at) * 1000, 1),
            "connection": "reused" if reused else "fresh",
            "status": status,
            "code": code,
            "request_id": request_id,
        })

    def _record_exception(self, bucket: list[dict], worker: int, at: float, reused: bool, error: Exception) -> None:
        self._note(bucket, {
            "worker": worker,
            "t_s": round(at - self.started, 3),
            "ts_ms": int(at * 1000),
            "elapsed_ms": round((time.time() - at) * 1000, 1),
            "connection": "reused" if reused else "fresh",
            "exception": repr(error),
        })

    def worker(self, worker: int, stop: float) -> None:
        conn = self._connect()
        used = 0  # requests answered on `conn`
        next_at = time.monotonic()
        while time.monotonic() < stop:
            at = time.time()
            good = False
            retried = False
            while True:
                reused = used > 0
                try:
                    status, request_id, body = self._get(conn)
                except (OSError, http.client.HTTPException) as error:
                    conn.close()
                    conn = self._connect()
                    used = 0
                    if reused and not retried:
                        # What a real client does for an idempotent request.
                        retried = True
                        with self.lock:
                            self.reconnects += 1
                            self._record_exception(self.reconnect_details, worker, at, reused, error)
                        continue
                    with self.lock:
                        self._record_exception(self.failures, worker, at, reused, error)
                    break
                used += 1
                good = status == 200
                if not good:
                    with self.lock:
                        self._record_status(worker, at, reused, status, request_id, body)
                break
            with self.lock:
                if good:
                    self.ok += 1
                else:
                    self.bad += 1
            next_at += self.interval
            time.sleep(max(0.0, next_at - time.monotonic()))
        conn.close()

    def run(self, pid: int) -> list[dict]:
        self.started = time.time()
        stop = time.monotonic() + self.duration
        threads = [threading.Thread(target=self.worker, args=(i, stop), daemon=True) for i in range(self.workers)]
        for t in threads:
            t.start()
        samples = []
        began = time.monotonic()
        while any(t.is_alive() for t in threads):
            rss, fds = proc_sample(pid)
            samples.append({"t": round(time.monotonic() - began, 1), "rss_kib": rss, "fds": fds})
            time.sleep(SAMPLE_EVERY_S)
        for t in threads:
            t.join()
        return samples


def read_log(path: Path) -> tuple[list[dict], list[dict]]:
    """Access-log lines and other (lifecycle, warning) lines from the gateway's stderr."""
    access, other = [], []
    for raw in path.read_text(errors="replace").splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            other.append({"raw": raw[:500]})
            continue
        if not isinstance(line, dict):
            other.append({"raw": raw[:500]})
        elif "request_id" in line and "ts_ms" in line:
            access.append(line)
        else:
            other.append(line)
    return access, other


def match_access_log(entries: list[dict], access: list[dict]) -> None:
    """Attaches the gateway's access-log line to every entry: by request id
    when the client got one, else every line within MATCH_WINDOW_MS."""
    by_id = {line["request_id"]: line for line in access}
    for entry in entries:
        if entry.get("request_id") in by_id:
            entry["access_log"] = by_id[entry["request_id"]]
            continue
        end = entry["ts_ms"] + entry["elapsed_ms"]
        near = [
            line for line in access
            if entry["ts_ms"] - MATCH_WINDOW_MS <= line["ts_ms"] <= end + MATCH_WINDOW_MS
        ]
        entry["access_log_near"] = near[:5]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    parser.add_argument("--duration", type=int, default=600)
    parser.add_argument("--rate", type=int, default=200, help="requests per second, total")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--report", required=True)
    parser.add_argument("--gateway-log", help="gateway stderr; default: <report stem>-gateway.log next to the report")
    args = parser.parse_args()
    if not Path("/proc/self/status").exists():
        raise SystemExit("short_soak.py needs Linux /proc")
    report_path = Path(args.report)
    log_path = Path(args.gateway_log) if args.gateway_log else report_path.with_name(f"{report_path.stem}-gateway.log")

    echo = EchoServer("soak", quiet=True)
    state = Path(tempfile.mkdtemp(prefix="zg-soak-"))
    os.chmod(state, 0o700)
    port = free_port()
    cfg = state / "gateway.json"
    cfg.write_text(json.dumps(config(port, echo.address, state)))
    traffic = Traffic(port, args.workers, args.rate, args.duration)
    with open(log_path, "wb") as log:
        # A file, not a pipe: nothing has to drain it, and it survives the run.
        proc = subprocess.Popen([args.binary, "serve", "--config", str(cfg)], stderr=log)
        try:
            wait_ready(proc, log_path)
            samples = traffic.run(proc.pid)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=75)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            echo.close()

    access, other = read_log(log_path)
    match_access_log(traffic.failures, access)
    match_access_log(traffic.reconnect_details, access)
    steady = [s for s in samples if s["t"] >= WARMUP_S] or samples
    base_rss = steady[0]["rss_kib"]
    max_rss = max(s["rss_kib"] for s in steady)
    fd_growth = max(s["fds"] for s in steady) - min(s["fds"] for s in steady)
    rss_limit = base_rss * RSS_GROWTH_FACTOR + RSS_GROWTH_SLACK_KIB
    total = traffic.ok + traffic.bad
    report = {
        "duration_s": args.duration,
        "rate": args.rate,
        "requests_ok": traffic.ok,
        "requests_bad": traffic.bad,
        "reconnects": traffic.reconnects,
        "rss_base_kib": base_rss,
        "rss_max_kib": max_rss,
        "rss_limit_kib": int(rss_limit),
        "fd_growth": fd_growth,
        "gateway_log": str(log_path),
        "access_log_lines": len(access),
        "gateway_exit_code": proc.returncode,
        "failures": traffic.failures,
        "reconnect_details": traffic.reconnect_details,
        "gateway_warnings": [line for line in other if line.get("level") in ("warn", "error") or "raw" in line][:DETAILS_MAX],
        "samples": samples,
    }
    report_path.write_text(json.dumps(report, indent=2))
    failures = []
    if traffic.bad:
        failures.append(f"{traffic.bad} requests were not 200")
    if traffic.ok < args.rate * args.duration * 0.5:
        failures.append(f"only {traffic.ok} requests completed")
    if traffic.reconnects > total * RECONNECT_MAX_RATIO:
        failures.append(f"{traffic.reconnects} reconnects (limit {RECONNECT_MAX_RATIO:.1%} of {total} requests)")
    if max_rss > rss_limit:
        failures.append(f"RSS grew to {max_rss} KiB (limit {int(rss_limit)})")
    if fd_growth > FD_GROWTH_MAX:
        failures.append(f"open fds grew by {fd_growth}")
    summary_keys = ("samples", "failures", "reconnect_details", "gateway_warnings")
    print(json.dumps({k: v for k, v in report.items() if k not in summary_keys}), flush=True)
    for detail in traffic.failures:
        print(f"bad request: {json.dumps(detail)}", file=sys.stderr)
    for f in failures:
        print(f"FAIL: {f}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
