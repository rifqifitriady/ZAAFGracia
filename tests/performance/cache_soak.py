"""Response cache soak: the cache under mixed object sizes, reloads and flushes.

Not part of the regular test run; the package workflow runs it for a short
time, and a manual run of 24 hours is recorded with the other NFR-10 evidence.
Checks, at every sample: `gatewayd_cache_bytes` is within
`gatewayd_cache_limit_bytes`, entries are within the entry limit; and at the
end: no more client errors than a small allowance, entries survive an
unrelated reload, fill bytes and fills in flight are back to 0, resident
memory did not
grow more than the allowed factor after warm-up, and the open file count did
not grow more than the allowed slack. The last two read
`process_resident_memory_bytes` and `process_open_fds`, which gatewayd takes
from /proc: they are meaningful on Linux only. The report is written as
measured. The gateway's stderr is kept next to the report
(`<report stem>-gateway.log`), so a failed run leaves its evidence behind.

    python3 tests/performance/cache_soak.py --output cache-soak.json [--duration 600]

Needs a gatewayd binary (GATEWAYD_BIN, default target/release/gatewayd) and the
packages in tests/integration/requirements.txt.
"""

from __future__ import annotations

import argparse
import copy
import json
import random
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "integration"))

from cache_upstream import CacheUpstream  # noqa: E402
from conftest import Gateway  # noqa: E402
from test_response_cache import cache_config, flush  # noqa: E402
from upstreams import free_port  # noqa: E402

WARMUP_S = 30
SAMPLE_EVERY_S = 5
RSS_GROWTH_FACTOR = 1.25
RSS_GROWTH_SLACK_KIB = 8 * 1024
FD_GROWTH_MAX = 16
# Client errors the run tolerates: a handful, plus one per 10,000 requests.
CLIENT_ERROR_ALLOWANCE = 5
CLIENT_ERROR_PER_REQUESTS = 10_000
OBJECTS = 2000
SIZES = (512, 4 * 1024, 64 * 1024, 256 * 1024)
STORE = {"max_total_bytes": 64 * 1024 * 1024, "max_entries": 1000}


def sample(text: str, series: str) -> float:
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--duration", type=int, default=600, help="seconds")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    upstream = CacheUpstream()
    for i in range(OBJECTS):
        upstream.rule(
            f"/api/o/{i}",
            headers=[("Cache-Control", f"max-age={5 + i % 10}")],
            total_bytes=SIZES[i % len(SIZES)],
        )
    port = free_port()
    workdir = Path(tempfile.mkdtemp(prefix="zaaf-cache-soak-"))
    config = cache_config(port, upstream.address, store=STORE, limits={"max_in_flight": 1024})
    gw = Gateway(config, workdir)
    stop = threading.Event()
    errors: list[str] = []
    requests = [0]

    def worker(seed: int) -> None:
        rng = random.Random(seed)
        with httpx.Client(timeout=10, base_url=gw.url, headers={"host": "api.localhost"}) as client:
            while not stop.is_set():
                try:
                    requests[0] += 1
                    r = client.get(f"/api/o/{rng.randrange(OBJECTS)}")
                    if r.status_code != 200:
                        errors.append(f"status {r.status_code}")
                except httpx.HTTPError as e:
                    errors.append(type(e).__name__)
                time.sleep(0.01)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(args.workers)]
    samples: list[dict] = []
    failures: list[str] = []
    started = time.monotonic()
    generation = 1
    last_reload = last_flush = started
    try:
        for t in threads:
            t.start()
        while time.monotonic() - started < args.duration:
            time.sleep(SAMPLE_EVERY_S)
            now = time.monotonic()
            text = gw.metrics()
            row = {
                "t": round(now - started, 1),
                "cache_bytes": sample(text, "gatewayd_cache_bytes"),
                "limit_bytes": sample(text, "gatewayd_cache_limit_bytes"),
                "cache_entries": sample(text, "gatewayd_cache_entries"),
                "limit_entries": sample(text, "gatewayd_cache_limit_entries"),
                "fill_bytes": sample(text, "gatewayd_cache_fill_bytes"),
                "rss_bytes": sample(text, "process_resident_memory_bytes"),
                "open_fds": sample(text, "process_open_fds"),
            }
            samples.append(row)
            if row["cache_bytes"] > row["limit_bytes"] or row["cache_entries"] > row["limit_entries"]:
                failures.append(f"over the limit at {row['t']}s")
            if now - last_reload >= 20:  # an unrelated change: entries must survive it
                generation += 1
                unrelated = copy.deepcopy(config)
                unrelated["spec"]["policies"].append(
                    {"id": f"spare{generation}", "kind": "ip_access", "allow": ["127.0.0.0/8"]}
                )
                before = sample(gw.metrics(), "gatewayd_cache_entries")
                gw.write_config(unrelated)
                code, _ = gw.admin("POST", "/v1/reload")
                if code != 200:
                    failures.append(f"reload answered {code}")
                elif before > 0 and sample(gw.metrics(), "gatewayd_cache_entries") == 0:
                    failures.append(f"an unrelated reload at {row['t']}s emptied the cache")
                last_reload = now
            if now - last_flush >= 60:
                code, _ = flush(gw)
                if code != 200:
                    failures.append(f"flush answered {code}")
                last_flush = now
        stop.set()
        for t in threads:
            t.join(timeout=15)
        time.sleep(3)
        final = gw.metrics()
    finally:
        stop.set()
        gw.stop()
        upstream.close()
        # Keep the gateway's log with the report; the rest of the working
        # directory is scratch.
        args.output.parent.mkdir(parents=True, exist_ok=True)
        log_copy = args.output.with_name(f"{args.output.stem}-gateway.log")
        shutil.copyfile(gw.log_path, log_copy)
        shutil.rmtree(workdir, ignore_errors=True)

    settled = [s for s in samples if s["t"] >= WARMUP_S]
    if settled:
        first, last = settled[0], settled[-1]
        if last["rss_bytes"] > first["rss_bytes"] * RSS_GROWTH_FACTOR + RSS_GROWTH_SLACK_KIB * 1024:
            failures.append("resident memory grew past the allowed factor")
        if last["open_fds"] - first["open_fds"] > FD_GROWTH_MAX:
            failures.append("open files grew past the allowed slack")
    allowed_errors = CLIENT_ERROR_ALLOWANCE + requests[0] // CLIENT_ERROR_PER_REQUESTS
    if len(errors) > allowed_errors:
        failures.append(f"{len(errors)} client errors in {requests[0]} requests (allowed {allowed_errors})")
    if sample(final, "gatewayd_cache_fill_bytes") != 0 or sample(final, "gatewayd_cache_fills_in_flight") != 0:
        failures.append("fills still hold bytes after the clients stopped")
    result = {
        "profile": {"duration_s": args.duration, "workers": args.workers, "objects": OBJECTS, "store": STORE},
        "samples": samples,
        "requests": requests[0],
        "client_errors": len(errors),
        "client_error_kinds": sorted(set(errors))[:10],
        "upstream_requests": upstream.count(),
        "final_cache_metrics": [l for l in final.splitlines() if l.startswith("gatewayd_cache_")],
        "failures": failures,
    }
    args.output.write_text(json.dumps(result, indent=2))
    print(json.dumps({"failures": failures, "client_errors": len(errors)}))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
