"""Response cache cost: the same 1 KiB object through a route without the
cache, a route that always hits, and a route that always misses, at a fixed
rate.

Not part of CI. Runs `oha` once per scenario and writes one JSON file with the
raw oha output of each, the versions and the gateway's own cache counters.
Nothing is judged here: the numbers are written as measured, and the
acceptance figures of the response cache design are compared by whoever runs
it, on the reference host.

    python3 tests/performance/cache_hit_miss.py --output cache.json \
        [--rate 1000] [--duration 60] [--oha oha]

Needs the release binary (`cargo build --release --locked -p gatewayd`, or
GATEWAYD_BIN) and the packages in tests/integration/requirements.txt.
Exit 2 when the load generator is not installed.
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "integration"))

OBJECT_BYTES = 1024


def config(port: int, upstream: str) -> dict:
    """Three routes on one backend: /plain (no cache), /hit and /miss (the same policy)."""
    from conftest import backend, make_config

    doc = make_config(port, [backend("origin", upstream)], limits={"max_in_flight": 4096})
    template = doc["spec"]["routes"][0]
    doc["spec"]["routes"] = [
        {**template, "id": name, "matches": [{"path": {"type": "PathPrefix", "value": f"/{name}/"}, "methods": ["GET", "HEAD"]}],
         "policy_ids": [] if name == "plain" else ["cache"]}
        for name in ("plain", "hit", "miss")
    ]
    doc["spec"]["policies"] = [{"id": "cache", "kind": "response_cache"}]
    doc["spec"]["response_cache_store"] = {"max_total_bytes": 536_870_912, "max_entries": 1_000_000}
    return doc


def run_oha(oha: str, rate: int, duration: int, url: str, extra: list[str]) -> dict:
    result = subprocess.run(
        [oha, "-q", str(rate), "-z", f"{duration}s", "--no-tui", "--output-format", "json",
         "-H", "host: api.localhost", *extra, url],
        capture_output=True, text=True, check=False,
    )
    if result.stdout.strip().startswith("{"):
        return json.loads(result.stdout)
    return {"stderr": result.stderr, "returncode": result.returncode}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--rate", type=int, default=1000)
    parser.add_argument("--duration", type=int, default=60, help="seconds per scenario")
    parser.add_argument("--oha", default="oha")
    args = parser.parse_args()
    if shutil.which(args.oha) is None:
        print(f"error: load generator `{args.oha}` not found; install oha or pass --oha", file=sys.stderr)
        return 2

    from cache_upstream import CacheUpstream
    from conftest import Gateway
    from upstreams import free_port

    upstream = CacheUpstream()
    upstream.default.body = b"x" * OBJECT_BYTES
    port = free_port()
    workdir = Path(tempfile.mkdtemp(prefix="zaaf-cache-perf-"))
    gw = Gateway(config(port, upstream.address), workdir)
    base = f"http://127.0.0.1:{port}"
    try:
        scenarios = {
            "plain": run_oha(args.oha, args.rate, args.duration, f"{base}/plain/object", []),
            "hit": run_oha(args.oha, args.rate, args.duration, f"{base}/hit/object", []),
            # A new path for every request, so every request is a miss and a fill.
            "miss": run_oha(args.oha, args.rate, args.duration, f"{base}/miss/[0-9]{{12}}", ["--rand-regex-url"]),
        }
        final = gw.metrics()
    finally:
        gw.stop()
        upstream.close()
        shutil.rmtree(workdir, ignore_errors=True)
    result = {
        "versions": {
            "gatewayd": next((l for l in final.splitlines() if l.startswith("gatewayd_build_info")), None),
            "oha": subprocess.run([args.oha, "--version"], capture_output=True, text=True).stdout.strip(),
            "python": platform.python_version(),
            "os": platform.platform(),
        },
        "profile": {"rate": args.rate, "duration_s": args.duration, "object_bytes": OBJECT_BYTES},
        "scenarios": scenarios,
        "cache_metrics": [l for l in final.splitlines() if l.startswith("gatewayd_cache_")],
        "upstream_requests": upstream.count(),
    }
    args.output.write_text(json.dumps(result, indent=2))
    print(json.dumps({name: (s.get("summary") or {}).get("successRate") for name, s in scenarios.items()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
