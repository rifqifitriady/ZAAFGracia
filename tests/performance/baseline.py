"""NFR-02/03 baseline: constant-rate load through `gatewayd serve`.

Not part of CI. Runs `oha` at a fixed rate against 100 routes on one local
echo upstream, samples /metrics every 10 s, and writes one JSON file with
the raw oha output, versions, the RSS/fd trend and the internal p99 of the
`pre_upstream` stage. Results are compared against NFR-02/03 and written
as measured, pass or fail; nothing is hidden.

    python3 tests/performance/baseline.py --output baseline.json \
        [--rate 1000] [--duration 900] [--routes 100] [--oha oha]

Needs the release binary (`cargo build --release --locked -p gatewayd`, or
GATEWAYD_BIN) and the packages in tests/integration/requirements.txt.
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "integration"))

from conftest import Gateway, backend, make_config  # noqa: E402
from upstreams import EchoServer, free_port  # noqa: E402

NFR02_ERROR_RATE = 0.001  # gateway errors < 0.1 %
NFR02_P99_SECONDS = 0.005  # internal stage p99 <= 5 ms
NFR03_RSS_BYTES = 512 * 1024 * 1024  # RSS <= 512 MiB


def config(port: int, upstream: str, routes: int) -> dict:
    doc = make_config(port, [backend("echo", upstream)], limits={"max_in_flight": 4096})
    template = doc["spec"]["routes"][0]
    doc["spec"]["routes"] = [
        {**template, "id": f"r{i}", "matches": [{"path": {"type": "PathPrefix", "value": f"/r{i}/"}, "methods": ["GET"]}]}
        for i in range(routes)
    ]
    return doc


def sample(text: str, series: str) -> float | None:
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


def histogram_p99(text: str, name: str, labels: str) -> float | None:
    """Upper bound of the first bucket holding 99 % of the observations."""
    buckets = []
    for line in text.splitlines():
        if line.startswith(f"{name}_bucket{{{labels},le=\""):
            le = line.split('le="', 1)[1].split('"', 1)[0]
            buckets.append((float("inf") if le == "+Inf" else float(le), float(line.rsplit(" ", 1)[1])))
    if not buckets or buckets[-1][1] == 0:
        return None
    total = buckets[-1][1]
    for bound, count in buckets:
        if count >= 0.99 * total:
            return bound
    return None


def snapshot(gw: Gateway) -> dict:
    text = gw.metrics()
    return {
        "t": time.time(),
        "rss_bytes": sample(text, "process_resident_memory_bytes"),
        "open_fds": sample(text, "process_open_fds"),
        "in_flight": sample(text, "gatewayd_in_flight"),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--rate", type=int, default=1000)
    parser.add_argument("--duration", type=int, default=900, help="seconds")
    parser.add_argument("--routes", type=int, default=100)
    parser.add_argument("--oha", default="oha")
    args = parser.parse_args()
    if shutil.which(args.oha) is None:
        print(f"error: load generator `{args.oha}` not found; install oha or pass --oha", file=sys.stderr)
        return 2

    upstream = EchoServer("baseline", quiet=True)
    port = free_port()
    workdir = Path(tempfile.mkdtemp(prefix="zaaf-baseline-"))
    # One URL per route; oha picks among them at random for every request.
    # (A regex such as r[0-9]{1,2} would also produce `/r05/`, which no
    # route matches, and count 404s in the error rate's denominator.)
    urls = workdir / "urls.txt"
    urls.write_text("".join(f"http://127.0.0.1:{port}/r{i}/x\n" for i in range(args.routes)))
    gw = Gateway(config(port, upstream.address, args.routes), workdir)
    trend: list[dict] = []
    stop = threading.Event()

    def sampler() -> None:
        while not stop.wait(10):
            trend.append(snapshot(gw))

    thread = threading.Thread(target=sampler, daemon=True)
    thread.start()
    try:
        oha = subprocess.run(
            [
                args.oha, "-q", str(args.rate), "-z", f"{args.duration}s", "--no-tui",
                "--output-format", "json", "-H", "host: api.localhost",
                "--urls-from-file", str(urls),
            ],
            capture_output=True, text=True, check=False,
        )
        stop.set()
        thread.join()
        trend.append(snapshot(gw))
        final = gw.metrics()
    finally:
        gw.stop()
        upstream.close()

    raw = json.loads(oha.stdout) if oha.stdout.strip().startswith("{") else {"stderr": oha.stderr, "returncode": oha.returncode}
    requests = sum(
        float(l.rsplit(" ", 1)[1]) for l in final.splitlines() if l.startswith("gatewayd_requests_total{")
    )
    gateway_errors = sum(
        float(l.rsplit(" ", 1)[1])
        for l in final.splitlines()
        if l.startswith("gatewayd_requests_total{") and 'status_class="5xx"' in l and 'error="none"' not in l
    )
    p99 = histogram_p99(final, "gatewayd_stage_duration_seconds", 'stage="pre_upstream"')
    peak_rss = max((s["rss_bytes"] or 0 for s in trend), default=None)
    error_rate = gateway_errors / requests if requests else None
    result = {
        "versions": {
            "gatewayd": next((l for l in final.splitlines() if l.startswith("gatewayd_build_info")), None),
            "oha": subprocess.run([args.oha, "--version"], capture_output=True, text=True).stdout.strip(),
            "python": platform.python_version(),
            "os": platform.platform(),
        },
        "profile": {"rate": args.rate, "duration_s": args.duration, "routes": args.routes},
        "oha": raw,
        "trend": trend,
        "gateway_requests": requests,
        "gateway_error_rate": error_rate,
        "pre_upstream_p99_seconds_bucket": p99,
        "peak_rss_bytes": peak_rss,
        "nfr": {
            "NFR-02_error_rate": "not measured" if error_rate is None else ("pass" if error_rate < NFR02_ERROR_RATE else "fail"),
            "NFR-02_stage_p99": "not measured" if p99 is None else ("pass" if p99 <= NFR02_P99_SECONDS else "fail"),
            "NFR-03_rss": "not measured" if not peak_rss else ("pass" if peak_rss <= NFR03_RSS_BYTES else "fail"),
        },
    }
    args.output.write_text(json.dumps(result, indent=2))
    print(json.dumps(result["nfr"]))
    return 0 if "fail" not in result["nfr"].values() else 1


if __name__ == "__main__":
    raise SystemExit(main())
