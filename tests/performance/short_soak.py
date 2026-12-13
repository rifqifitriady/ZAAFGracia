"""Short soak for the v0.1 release (spec §1 Evidence: the 24 h soak is "not
measured"; this bounded run is the automated substitute).

Runs the release gatewayd against a local echo upstream at a fixed request
rate, samples the gateway's RSS and open file descriptors from /proc, and
fails on any non-200 answer, on RSS growth beyond the bound, or on a file
descriptor leak. Linux only. Writes a JSON report.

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


def wait_ready(proc: subprocess.Popen, timeout: float = 40) -> None:
    deadline = time.monotonic() + timeout
    assert proc.stderr is not None
    while time.monotonic() < deadline:
        line = proc.stderr.readline()
        if not line:
            raise SystemExit(f"gatewayd exited early with {proc.wait()}")
        if b'"event":"ready"' in line:
            threading.Thread(target=lambda: proc.stderr.read(), daemon=True).start()
            return
    raise SystemExit("gatewayd did not become ready")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    parser.add_argument("--duration", type=int, default=600)
    parser.add_argument("--rate", type=int, default=200, help="requests per second, total")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--report", required=True)
    args = parser.parse_args()
    if not Path("/proc/self/status").exists():
        raise SystemExit("short_soak.py needs Linux /proc")

    echo = EchoServer("soak", quiet=True)
    state = Path(tempfile.mkdtemp(prefix="zg-soak-"))
    os.chmod(state, 0o700)
    port = free_port()
    cfg = state / "gateway.json"
    cfg.write_text(json.dumps(config(port, echo.address, state)))
    proc = subprocess.Popen([args.binary, "serve", "--config", str(cfg)], stderr=subprocess.PIPE)
    try:
        wait_ready(proc)
        counts = {"ok": 0, "bad": 0}
        lock = threading.Lock()
        stop = time.monotonic() + args.duration
        interval = args.workers / args.rate

        def worker() -> None:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            next_at = time.monotonic()
            while time.monotonic() < stop:
                try:
                    conn.request("GET", "/api/soak", headers={"Host": "api.localhost"})
                    response = conn.getresponse()
                    response.read()
                    good = response.status == 200
                except (OSError, http.client.HTTPException):
                    good = False
                    conn.close()
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                with lock:
                    counts["ok" if good else "bad"] += 1
                next_at += interval
                time.sleep(max(0.0, next_at - time.monotonic()))

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(args.workers)]
        for t in threads:
            t.start()
        samples = []
        started = time.monotonic()
        while any(t.is_alive() for t in threads):
            rss, fds = proc_sample(proc.pid)
            samples.append({"t": round(time.monotonic() - started, 1), "rss_kib": rss, "fds": fds})
            time.sleep(SAMPLE_EVERY_S)
        for t in threads:
            t.join()

        steady = [s for s in samples if s["t"] >= WARMUP_S] or samples
        base_rss = steady[0]["rss_kib"]
        max_rss = max(s["rss_kib"] for s in steady)
        fd_growth = max(s["fds"] for s in steady) - min(s["fds"] for s in steady)
        rss_limit = base_rss * RSS_GROWTH_FACTOR + RSS_GROWTH_SLACK_KIB
        report = {
            "duration_s": args.duration,
            "rate": args.rate,
            "requests_ok": counts["ok"],
            "requests_bad": counts["bad"],
            "rss_base_kib": base_rss,
            "rss_max_kib": max_rss,
            "rss_limit_kib": int(rss_limit),
            "fd_growth": fd_growth,
            "samples": samples,
        }
        Path(args.report).write_text(json.dumps(report, indent=2))
        failures = []
        if counts["bad"]:
            failures.append(f"{counts['bad']} requests were not 200")
        if counts["ok"] < args.rate * args.duration * 0.5:
            failures.append(f"only {counts['ok']} requests completed")
        if max_rss > rss_limit:
            failures.append(f"RSS grew to {max_rss} KiB (limit {int(rss_limit)})")
        if fd_growth > FD_GROWTH_MAX:
            failures.append(f"open fds grew by {fd_growth}")
        print(json.dumps({k: v for k, v in report.items() if k != "samples"}))
        for f in failures:
            print(f"FAIL: {f}", file=sys.stderr)
        return 1 if failures else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=75)
        except subprocess.TimeoutExpired:
            proc.kill()
        echo.close()


if __name__ == "__main__":
    sys.exit(main())
