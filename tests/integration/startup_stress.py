"""Starts and stops the real gatewayd many times and counts the deaths from a signal.

Not a test: the end-to-end suite starts gatewayd a few hundred times per run, and a crash at start-up
that happens once in a few thousand starts needs far more starts to be measured. This script starts
gatewayd with the configurations the end-to-end tests use (plain HTTP, HTTP/2, an exposed metrics
address, HTTPS, a Lua plugin, a Python plugin server, active health probes), waits for the ready line,
stops it, and reports how every process ended. Several run at once, so that the scheduler gets in the
way as it does on a busy runner.

    python tests/integration/startup_stress.py --cycles 2000 --parallel 6

Exits 1 when any process died from SIGSEGV, SIGBUS, SIGILL, SIGFPE or SIGABRT, or never became ready.
With core dumps on (`scripts/ci-cores.sh`), every such death leaves a core file.
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import env_hammer
from conftest import REPO, backend, make_config
from pki import TestCa
from plugin_servers import FakePlugin

# Deaths that are bugs. SIGINT and SIGKILL are ours (the stop, the timeout).
CRASH_SIGNALS = {signal.SIGSEGV, signal.SIGBUS, signal.SIGILL, signal.SIGFPE, signal.SIGABRT}
READY_TIMEOUT = 40
STOP_TIMEOUT = 15

LUA_MANIFEST = {
    "version": "0.1.0",
    "sdk_version": "gateway.lua/v1",
    "entrypoint": "plugin.lua",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "limits": {"max_instructions": 100000, "max_memory_bytes": 8388608, "max_execution_ms": 10},
    "config_schema": {"type": "object"},
}
LUA_SCRIPT = (
    "return { before_upstream = function(ctx, config) return { request_header_mutations = "
    "{ { op = 'set', name = 'x-stress', values = { '1' } } } } end }"
)


class Ports:
    """Listen ports outside the kernel's ephemeral range, none reused soon."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._recent: collections.deque[int] = collections.deque(maxlen=3000)

    def take(self) -> int:
        rng = random.SystemRandom()
        with self._lock:
            while True:
                port = rng.randrange(20000, 32000)
                if port in self._recent:
                    continue
                with socket.socket() as probe:
                    try:
                        probe.bind(("127.0.0.1", port))
                    except OSError:
                        continue
                self._recent.append(port)
                return port


class Shared:
    """What every cycle of a configuration shares: certificates, a plugin bundle, a plugin server."""

    def __init__(self, root: Path) -> None:
        self.root = root
        ca = TestCa(root)
        issued = ca.issue("gateway", ["api.localhost", "127.0.0.1"])
        self.tls = {"certificate_file": str(issued.cert_file), "private_key_file": str(issued.key_file)}
        bundle = root / "bundles" / "stress"
        bundle.mkdir(parents=True)
        (bundle / "manifest.json").write_text(json.dumps({"id": "stress", **LUA_MANIFEST}))
        (bundle / "plugin.lua").write_text(LUA_SCRIPT)
        self.plugin_root = str(root / "bundles")
        self.fake = FakePlugin(directory=tempfile.mkdtemp(prefix="zaaf-py-", dir="/tmp"))

    def close(self) -> None:
        self.fake.stop()


def route_plugins(config: dict, plugin_ids: list[str]) -> dict:
    config["spec"]["routes"][0]["plugin_ids"] = plugin_ids
    return config


def build(name: str, port: int, shared: Shared) -> dict:
    upstream = backend("up", "127.0.0.1:9")
    if name == "minimal":
        return make_config(port, [upstream])
    if name == "http2":
        return make_config(port, [upstream], http2=True)
    if name == "metrics-exposed":
        return make_config(port, [upstream], telemetry={"metrics_address": "0.0.0.0:0"})
    if name == "tls":
        return make_config(port, [upstream], http2=True, tls=shared.tls)
    if name == "lua":
        config = make_config(port, [upstream])
        spec = config["spec"]
        spec["plugins"] = [{"id": "p", "bundle": "stress", "config": {}}]
        spec["plugin_root"] = shared.plugin_root
        spec["lua_executor"] = {"threads": 2, "queue_capacity": 64, "queue_timeout_ms": 1000}
        return route_plugins(config, ["p"])
    if name == "python-plugin":
        config = make_config(port, [upstream])
        spec = config["spec"]
        spec["plugin_servers"] = [
            {
                "id": "enrich",
                "socket_path": shared.fake.socket,
                "max_in_flight": 8,
                "queue_capacity": 8,
                "queue_timeout_ms": 50,
                "connect_timeout_ms": 500,
                "circuit": {"failure_threshold": 3, "open_ms": 500},
            }
        ]
        spec["plugins"] = [
            {
                "id": "p",
                "kind": "python",
                "server": "enrich",
                "plugin": "enrich",
                "config": {},
                "input_headers": ["x-user"],
                "owned_headers": ["x-tier"],
                "deadline_ms": 200,
                "failure_mode": "closed",
                "allow_reject": False,
            }
        ]
        return route_plugins(config, ["p"])
    if name == "cache":
        # The response cache of the E4a branch: a route bound to a `response_cache` policy.
        config = make_config(port, [upstream])
        config["spec"]["policies"] = [{"id": "cache", "kind": "response_cache"}]
        config["spec"]["routes"][0]["policy_ids"] = ["cache"]
        config["spec"]["response_cache_store"] = {}
        return config
    if name == "active-health":
        upstream["health"] = {
            "active": {"interval_ms": 1000, "timeout_ms": 500, "unhealthy_threshold": 1, "healthy_threshold": 1, "path": "/healthz"}
        }
        return make_config(port, [upstream])
    raise ValueError(name)


CONFIGS = ["minimal", "http2", "metrics-exposed", "tls", "lua", "python-plugin", "active-health"]


def describe(returncode: int | None) -> str:
    if returncode is None:
        return "still running"
    if returncode < 0:
        try:
            return f"killed by {signal.Signals(-returncode).name}"
        except ValueError:
            return f"killed by signal {-returncode}"
    return f"exit code {returncode}"


def one_cycle(
    index: int,
    name: str,
    gatewayd: Path,
    shared: Shared,
    ports: Ports,
    work: Path,
    stop_with: signal.Signals = signal.SIGINT,
    preload: Path | None = None,
) -> dict:
    """Starts gatewayd once, waits for ready, stops it with `stop_with`. Returns how it went."""
    directory = Path(tempfile.mkdtemp(prefix="cycle-", dir=work))
    port = ports.take()
    config = build(name, port, shared)
    admin_dir = os.path.dirname(config["spec"]["admin"]["socket_path"])
    config_path = directory / "gateway.json"
    config_path.write_text(json.dumps(config))
    log_path = directory / "stderr"
    out_path = directory / "stdout"
    result = {"cycle": index, "config": name, "port": port, "phase": "start", "outcome": "ok", "pid": None}
    started = time.monotonic()
    with open(log_path, "wb") as log, open(out_path, "wb") as out:
        env = None
        if preload:
            # glibc's setenv frees the old environment array only when the grown array no longer fits its
            # allocation, which depends on how many variables there are: vary the count.
            env = {**os.environ, "LD_PRELOAD": str(preload)}
            env.update({f"ZAAF_PAD_{i}": "x" for i in range(random.randrange(4))})
        proc = subprocess.Popen([str(gatewayd), "serve", "--config", str(config_path)], stdout=out, stderr=log, env=env)
        result["pid"] = proc.pid
        try:
            deadline = started + READY_TIMEOUT
            ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                if b'"event":"ready"' in log_path.read_bytes():
                    ready = True
                    break
                time.sleep(0.005)
            if ready:
                result["phase"] = "stop"
                result["ready_s"] = round(time.monotonic() - started, 3)
                time.sleep(random.choice([0, 0, 0.05, 0.3]))
                if proc.poll() is None:
                    proc.send_signal(stop_with)
                try:
                    proc.wait(timeout=STOP_TIMEOUT)
                except subprocess.TimeoutExpired:
                    result["outcome"] = "did not stop"
                    proc.kill()
                    proc.wait()
            elif proc.poll() is None:
                result["outcome"] = "not ready"
                proc.kill()
                proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    code = proc.returncode
    result["end"] = describe(code)
    if code is not None and code < 0 and signal.Signals(-code) in CRASH_SIGNALS:
        result["outcome"] = "crash"
    elif result["outcome"] == "ok" and result["phase"] == "start":
        # Gone before ready without a signal: a start that failed on its own terms.
        result["outcome"] = "start failed"
    elif result["outcome"] == "ok" and code == -signal.SIGINT:
        # Our SIGINT came before Pingora installed its handler, so the default action ended the process.
        result["outcome"] = "stopped early"
    elif result["outcome"] == "ok" and code not in (0, None):
        result["outcome"] = "unclean stop"
    if result["outcome"] not in ("ok", "stopped early"):
        result["stderr"] = log_path.read_text(errors="replace")[-4000:]
    shutil.rmtree(directory, ignore_errors=True)
    shutil.rmtree(admin_dir, ignore_errors=True)
    return result


def drop_core(pid: int | None) -> None:
    """Removes the core of process `pid`, when core dumps go to a folder (see scripts/ci-cores.sh)."""
    try:
        pattern = Path("/proc/sys/kernel/core_pattern").read_text().strip()
    except OSError:
        return
    if pid is None or not pattern.startswith("/"):
        return
    for path in glob.glob(f"{os.path.dirname(pattern)}/core.*.{pid}.*"):
        try:
            os.unlink(path)
        except OSError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cycles", type=int, default=1000)
    parser.add_argument("--parallel", type=int, default=6)
    parser.add_argument("--max-minutes", type=float, default=15, help="stop starting new cycles after this long")
    parser.add_argument("--configs", default=",".join(CONFIGS), help="comma separated; default all")
    parser.add_argument(
        "--gatewayd",
        action="append",
        help="[LABEL=]PATH of a binary; repeat to compare binaries (cycles alternate between them, so they share the machine's conditions)",
    )
    parser.add_argument("--with-cache", action="append", default=[], help="LABEL of a binary that also runs the `cache` configuration")
    parser.add_argument(
        "--keep-late-cores",
        type=int,
        default=3,
        help="a process that crashes after it was ready is the known shutdown crash: keep the core of this many and delete the others, so that they do not crowd out the core of a crash before ready",
    )
    parser.add_argument(
        "--hammer",
        action="store_true",
        help="load getenv_hammer.c into every gatewayd: a thread that reads the environment in a loop (Linux), which makes a late setenv crash the process",
    )
    parser.add_argument("--summary", help="write the JSON summary here")
    parser.add_argument("--canary", action="store_true", help="start one gatewayd, kill it with SIGABRT, and expect that to be reported")
    args = parser.parse_args()

    binaries: dict[str, Path] = {}
    for spec in args.gatewayd or [os.environ.get("GATEWAYD_BIN", str(REPO / "target" / "release" / "gatewayd"))]:
        label, _, path = spec.partition("=") if "=" in spec else ("gatewayd", "", spec)
        binaries[label] = Path(path)
        if not binaries[label].exists():
            print(f"{path} not found", file=sys.stderr)
            return 2
    labels = list(binaries)
    base = args.configs.split(",")
    plan = {label: base + (["cache"] if label in args.with_cache else []) for label in labels}
    work = Path(tempfile.mkdtemp(prefix="stress-", dir="/tmp"))
    shared = Shared(work)
    ports = Ports()
    preload = env_hammer.build(work) if args.hammer else None
    if args.canary:
        # Proves that a crash is seen as one (and, with core dumps on, leaves a core).
        try:
            result = one_cycle(0, "minimal", binaries[labels[0]], shared, ports, work, stop_with=signal.SIGABRT)
        finally:
            shared.close()
            shutil.rmtree(work, ignore_errors=True)
        print(result)
        return 0 if result["outcome"] == "crash" else 1
    stop_at = time.monotonic() + args.max_minutes * 60
    results: list[dict] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        if time.monotonic() > stop_at:
            return
        label = labels[index % len(labels)]
        names = plan[label]
        name = names[(index // len(labels)) % len(names)]
        try:
            result = one_cycle(index, name, binaries[label], shared, ports, work, preload=preload)
        except Exception as error:  # the harness itself failed; keep going and say so
            result = {"cycle": index, "config": name, "outcome": "harness error", "end": repr(error)}
        result["binary"] = label
        with lock:
            if result["outcome"] == "crash" and result.get("phase") == "stop":
                late = sum(1 for r in results if r["outcome"] == "crash" and r.get("phase") == "stop")
                if late >= args.keep_late_cores:
                    drop_core(result.get("pid"))
            results.append(result)
            if result["outcome"] not in ("ok", "stopped early"):
                print(f"cycle {index} {label} [{name}] pid {result.get('pid')}: {result['outcome']} ({result.get('end')})", flush=True)
                if result.get("stderr"):
                    print(result["stderr"], flush=True)
            elif len(results) % 200 == 0:
                print(f"{len(results)} cycles done", flush=True)

    began = time.monotonic()
    try:
        with ThreadPoolExecutor(max_workers=args.parallel) as pool:
            list(pool.map(worker, range(args.cycles)))
    finally:
        shared.close()
        shutil.rmtree(work, ignore_errors=True)

    elapsed = time.monotonic() - began
    lines = [f"{len(results)} of {args.cycles} cycles in {elapsed:.0f}s with {args.parallel} at a time", ""]
    lines.append("| binary | starts | crashed before ready | crashed after ready | not ready or failed |")
    lines.append("|---|---|---|---|---|")
    for label in labels:
        mine = [r for r in results if r["binary"] == label]
        crashed = [r for r in mine if r["outcome"] == "crash"]
        lines.append(
            f"| {label} | {len(mine)} | {sum(1 for r in crashed if r['phase'] == 'start')} | "
            f"{sum(1 for r in crashed if r['phase'] == 'stop')} | "
            f"{sum(1 for r in mine if r['outcome'] not in ('ok', 'crash', 'stopped early'))} |"
        )
    outcomes = sorted({r["outcome"] for r in results})
    lines += ["", "By configuration (every binary together):", ""]
    lines.append("| config | " + " | ".join(outcomes) + " |")
    lines.append("|---|" + "---|" * len(outcomes))
    for n in sorted({r["config"] for r in results}):
        count = collections.Counter(r["outcome"] for r in results if r["config"] == n)
        lines.append(f"| {n} | " + " | ".join(str(count[o]) for o in outcomes) + " |")
    lines.append("")
    for r in results:
        if r["outcome"] == "crash":
            lines.append(f"- cycle {r['cycle']} {r['binary']} [{r['config']}] pid {r['pid']}, {r['end']}, in phase {r['phase']}")
    text = "\n".join(lines)
    print(text)
    if args.summary:
        Path(args.summary).write_text(json.dumps({"results": results, "text": text}, indent=1))
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a") as handle:
            handle.write("### Start-up stress\n\n" + text + "\n")
    bad = [r for r in results if r["outcome"] not in ("ok", "stopped early")]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
