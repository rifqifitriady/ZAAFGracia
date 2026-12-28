"""FR-19 / C4 spec section 16: the latency profile of Python plugins, five scenarios.

Not part of CI. Needs the release binary (`cargo build --release --locked -p gatewayd`, or GATEWAYD_BIN), the
packages in tests/integration/requirements.txt and the load generator `oha` on PATH. The gateway and the real plugin
server (python/plugin-server, started from the checkout as a subprocess) run on this host. The upstream is an echo
server in a separate process on this host, or an existing one given with --upstream HOST:PORT (for example on another
machine, so that the upstream does not compete with the gateway for the processors). The load generator runs on this
host as well. The placement is written into the result, because it changes what the numbers mean. Results are written
as measured, pass or fail; nothing is hidden. Run it on the lab VM, once per architecture, with the defaults:

    python3 tests/performance/plugin_profile.py --output plugin-profile-amd64.json \
        [--rate 1000] [--duration 300] [--warmup 60] [--concurrency 32] [--scenarios ABCDE] [--oha oha] \
        [--upstream HOST:PORT]

A: route without a plugin (control). B: no-op plugin, one input header. C: plugin that waits 5 ms (async).
D: offered load at twice the capacity of the server, with a plugin-free route alongside; the answers to refused
requests are timed by the gateway (access log), not by a client. E: the server is killed during load and started again
after --restart-delay seconds (default 1, the `RestartSec` of the unit). Scenario E needs a run long enough to see the
circuit reopen and the gateway settle (see e_min_duration); it judges the memory and descriptors of the gateway
process, not those of the restarted server. It measures the gateway side only: the real systemd restart and the
watchdog are checked on the VM.

Latency: `oha` runs with `--latency-correction`, so its percentiles (used for the end-to-end verdict of B and the
control verdict of D) count from the moment a request was due, not from the moment it was sent; the prober of E counts
the same way. The plugin stage is the gateway's own timing and is not affected. A scenario also has verdicts about its
sample (`<S>_load_tool_ok`, `<S>_offered_rate_reached`, `<S>_access_log_complete`): the load tool printed a result and
reached at least 95 % of the offered rate, and the access log lost nothing and holds one line per counted request. The
error rates include the requests the load tool could not complete. The exit status is 1 when a verdict failed or none
passed, 2 when the run was refused.

Memory: the gateway reports `process_resident_memory_bytes` with a fixed 4096-byte page factor, so its absolute value
can be off on a host with larger pages; the verdicts compare the gateway with itself (a ratio), which is not affected.
The server's memory is read from `ps` in kilobytes and is reported for information only.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import select
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from importlib import metadata
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "integration"))

from conftest import Gateway, backend, make_config  # noqa: E402
from real_plugin_server import server_environment  # noqa: E402
from upstreams import EchoServer, free_port  # noqa: E402

HOST = {"host": "api.localhost"}
SERVER_ID = "enrich"

# The proposals of spec section 16, to be confirmed or revised by the first measured run.
B_STAGE_P95_MS, B_STAGE_P99_MS, B_E2E_P99_OVER_A_MS = 1.5, 4.0, 6.0
C_STAGE_P99_MS, ERROR_RATE = 10.0, 0.001
OFFERED_RATE_FLOOR = 0.95  # the load tool must reach this share of the offered rate, or the sample is too thin to judge
LOG_WAIT_S = 5.0  # the access log is written by a background thread: how long to wait for the last lines
D_CONTROL_P99_FACTOR = 1.2
E_RECOVERY_MARGIN_S = 2.0  # this plan's margin for the circuit to notice the restart (spec: open_ms + restart time)
E_RSS_GROWTH, E_FD_GROWTH = 1.10, 8  # this plan's reading of "no growth" after recovery, for the gateway process
E_OPEN_MS = 10000  # circuit open_ms of the gateway for a plugin server (spec section 10)
E_SETTLE_S, E_WINDOW_S = 5.0, 10.0  # seconds after recovery before, and seconds before the kill and after the settle, that are compared

MANIFEST = {
    "id": "profile",
    "version": "0.1.0",
    "sdk_version": "gateway.python/v1",
    "entrypoint": "plugin.py",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "config_schema": {
        "type": "object",
        "properties": {"work_ms": {"type": "integer", "minimum": 0, "maximum": 1000}},
        "required": ["work_ms"],
        "additionalProperties": False,
    },
}
SOURCE = '''"""Profile plugin: waits config.work_ms (async) and sets one header."""

import asyncio

from gateway_plugin_sdk import Continue, Mutation, Request, before_upstream


@before_upstream
async def handle(request: Request) -> Continue:
    work = request.config["work_ms"]
    if work:
        await asyncio.sleep(work / 1000)
    return Continue([Mutation.set("x-profile", "1")])
'''


# ---- the plugin server ---------------------------------------------------------------------------------


class PluginServer:
    """The real server as a subprocess. `kill()` is a crash, `start()` the restart systemd would do."""

    START_TIMEOUT_S = 15

    def __init__(self, max_in_flight: int = 64) -> None:
        # A fixed /tmp, not the platform's temporary directory: a socket path is limited to about 100 bytes, and
        # mkdtemp makes the name unique.
        self.directory = Path(tempfile.mkdtemp(prefix="zaaf-pp-", dir="/tmp"))
        self.proc: subprocess.Popen[bytes] | None = None
        try:
            self.socket = str(self.directory / "enrich.sock")
            plugins = self.directory / "plugins"
            target = plugins / "profile"
            target.mkdir(parents=True)
            for path in (plugins, target):
                os.chmod(path, 0o755)  # the loader refuses group- or world-writable files
            (target / "manifest.json").write_text(json.dumps(MANIFEST))
            (target / "plugin.py").write_text(SOURCE)
            for path in target.iterdir():
                os.chmod(path, 0o644)
            self.config = self.directory / "server.json"
            self.config.write_text(json.dumps({"socket_path": self.socket, "plugin_dir": str(plugins), "max_in_flight": max_in_flight}))
            self.log_path = self.directory / "server.log"
            self.start()
        except BaseException:
            # The caller never gets an object whose stop() it could call: stop the process and remove the directory here.
            self.stop()
            raise

    def start(self) -> None:
        with open(self.log_path, "ab") as log:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "gateway_plugin_server.main", "--config", str(self.config)],
                env=server_environment(), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            )
        end = time.monotonic() + self.START_TIMEOUT_S
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise RuntimeError(f"plugin server exited {self.proc.returncode}:\n{self.log_path.read_text()}")
            if self._accepts():
                return
            time.sleep(0.05)
        raise RuntimeError(f"plugin server did not listen within {self.START_TIMEOUT_S} s:\n{self.log_path.read_text()}")

    def _accepts(self) -> bool:
        import socket

        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(self.socket)
            return True
        except OSError:
            return False
        finally:
            probe.close()

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()

    def rss_bytes(self) -> int | None:
        if self.proc is None or self.proc.poll() is not None:
            return None
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(self.proc.pid)], capture_output=True, text=True, check=False).stdout.strip()
        return int(out) * 1024 if out.isdigit() else None

    def open_fds(self) -> int | None:
        if self.proc is None or self.proc.poll() is not None:
            return None
        try:
            return len(os.listdir(f"/proc/{self.proc.pid}/fd"))
        except OSError:
            return None  # not Linux

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        shutil.rmtree(self.directory, ignore_errors=True)


# ---- gateway configuration -------------------------------------------------------------------------------


def binding(plugin_id: str, work_ms: int, owned: str, deadline_ms: int) -> dict:
    return {
        "id": plugin_id, "kind": "python", "server": SERVER_ID, "plugin": "profile", "config": {"work_ms": work_ms},
        "input_headers": ["x-user"], "owned_headers": [owned], "deadline_ms": deadline_ms,
        "failure_mode": "closed", "allow_reject": False,
    }


def gateway_config(port: int, upstream: str, socket_path: str, *, work_ms: int = 5, deadline_ms: int = 20, **server: object) -> dict:
    """Routes `/plain/`, `/noop/` (work 0 ms) and `/work/` (work `work_ms`), one plugin server."""
    doc = make_config(port, [backend("echo", upstream)], limits={"max_in_flight": 4096})
    template = doc["spec"]["routes"][0]

    def route(name: str, plugin_ids: list[str]) -> dict:
        return {**template, "id": name, "plugin_ids": plugin_ids, "matches": [{"path": {"type": "PathPrefix", "value": f"/{name}/"}, "methods": ["GET"]}]}

    doc["spec"]["routes"] = [route("plain", []), route("noop", ["noop"]), route("work", ["work"])]
    doc["spec"]["plugin_servers"] = [{"id": SERVER_ID, "socket_path": socket_path, **server}]
    doc["spec"]["plugins"] = [binding("noop", 0, "x-profile", deadline_ms), binding("work", work_ms, "x-profile", deadline_ms)]
    return doc


# ---- measuring ---------------------------------------------------------------------------------------------


def sample(text: str, series: str) -> float | None:
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


def buckets(text: str, name: str, labels: str) -> list[tuple[float, float]]:
    out = []
    for line in text.splitlines():
        if line.startswith(f'{name}_bucket{{{labels},le="'):
            le = line.split('le="', 1)[1].split('"', 1)[0]
            out.append((float("inf") if le == "+Inf" else float(le), float(line.rsplit(" ", 1)[1])))
    return out


def delta(before: list[tuple[float, float]], after: list[tuple[float, float]]) -> list[tuple[float, float]]:
    seen = dict(before)
    return [(bound, count - seen.get(bound, 0.0)) for bound, count in after]


def upper_bound(cumulative: list[tuple[float, float]], q: float) -> float | None:
    """The upper bound of the first bucket that holds the fraction `q` of the observations (None: above the last bound)."""
    if not cumulative or cumulative[-1][1] <= 0:
        return None
    for bound, count in cumulative:
        if count >= q * cumulative[-1][1]:
            return None if bound == float("inf") else bound
    return None


def percentile(values: list[float], q: float) -> float | None:
    """The value at rank int(q * n) of the sorted values: the upper rank, so it is never below the nearest-rank
    percentile (for q = 0.99 and n = 100 it is the maximum). Nothing is interpolated or invented."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def ms(seconds: float | None) -> float | None:
    return None if seconds is None else seconds * 1000


def judge(value: float | None, limit: float, *, below: bool = True, strict: bool = False) -> str:
    """`pass` when the value is within the limit (`strict`: beyond it, for "below 0.1 %" and the like)."""
    if value is None:
        return "not measured"
    if strict:
        return "pass" if (value < limit if below else value > limit) else "fail"
    return "pass" if (value <= limit if below else value >= limit) else "fail"


def judge_error_rate(value: float | None) -> str:
    """The spec asks for an error rate *below* 0.1 %."""
    return judge(value, ERROR_RATE, strict=True)


def median(rows: list[dict], key: str) -> float | None:
    values = [row[key] for row in rows if row.get(key) is not None]
    return statistics.median(values) if values else None


def judge_recovery(probed: bool, recovery_s: float | None, limit_s: float) -> dict[str, str]:
    """`not measured` only when the prober saw nothing after the kill. A gateway that never answers 200 again fails."""
    names = ("E_recovered", "E_recovery_within_open_ms_plus_restart_time")
    if not probed:
        return dict.fromkeys(names, "not measured")
    if recovery_s is None:
        return dict.fromkeys(names, "fail")
    return {names[0]: "pass", names[1]: judge(recovery_s, limit_s)}


def gateway_growth(before_rows: list[dict], after_rows: list[dict]) -> dict[str, str]:
    """Memory and descriptors of the GATEWAY process, medians before the kill against medians after the recovery.

    No sample before the kill: not measured (the sampler never worked). Samples before but none after: fail, because
    nothing shows that the gateway is still there and healthy."""
    keys = {"E_no_gateway_rss_growth": "gateway_rss_bytes", "E_no_gateway_fd_growth": "gateway_open_fds"}
    before = {name: median(before_rows, key) for name, key in keys.items()}
    if None in before.values():
        return dict.fromkeys(keys, "not measured")
    after = {name: median(after_rows, key) for name, key in keys.items()}
    if None in after.values():
        return dict.fromkeys(keys, "fail")
    return {
        "E_no_gateway_rss_growth": judge(after["E_no_gateway_rss_growth"], before["E_no_gateway_rss_growth"] * E_RSS_GROWTH),
        "E_no_gateway_fd_growth": judge(after["E_no_gateway_fd_growth"], before["E_no_gateway_fd_growth"] + E_FD_GROWTH),
    }


def judge_overload(durations_ms: list[float], limit_ms: float) -> str:
    """No refused request at all means the overload was never reached: that is a failed run, not a pass."""
    return "fail" if not durations_ms else judge(percentile(durations_ms, 0.99), limit_ms)


def e_min_duration(restart_delay: float) -> int:
    """Shortest --duration for scenario E: the kill is at 30 % of the run; after it the circuit stays open for
    `open_ms`, the server is away `restart_delay`, then come the margin, the settle time and a window to compare."""
    after_kill = E_OPEN_MS / 1000 + restart_delay + E_RECOVERY_MARGIN_S + E_SETTLE_S + E_WINDOW_S
    return int(after_kill / 0.7) + 1


class Sampler(threading.Thread):
    """Gateway and plugin-server samples every `period` seconds: memory, descriptors, server state."""

    def __init__(self, gw: Gateway, server: PluginServer, period: float = 1.0) -> None:
        super().__init__(daemon=True)
        self.gw, self.server, self.period = gw, server, period
        self.stop_event = threading.Event()
        self.samples: list[dict] = []

    def run(self) -> None:
        series = f'{{server="{SERVER_ID}"}}'
        while not self.stop_event.wait(self.period):
            try:
                text = self.gw.metrics()
            except Exception:
                continue
            self.samples.append({
                "t": time.time(),
                "gateway_rss_bytes": sample(text, "process_resident_memory_bytes"),
                "gateway_open_fds": sample(text, "process_open_fds"),
                "plugin_rss_bytes": self.server.rss_bytes(),
                "plugin_open_fds": self.server.open_fds(),
                "queue_depth": sample(text, f"gatewayd_plugin_server_queue_depth{series}"),
                "in_flight": sample(text, f"gatewayd_plugin_server_in_flight{series}"),
                "circuit_state": sample(text, f"gatewayd_plugin_circuit_state{series}"),
                "server_up": sample(text, f"gatewayd_plugin_server_up{series}"),
            })

    def finish(self) -> list[dict]:
        self.stop_event.set()
        if self.is_alive():
            self.join()
        return self.samples

    def __enter__(self) -> "Sampler":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.finish()


class Prober(threading.Thread):
    """One request at a time on one route, one every `interval` seconds: (time, status, code, latency ms).

    The latency of a probe is counted from the moment it was due, not from the moment it was sent, so that a stall
    of the gateway shows up in every probe that had to wait (no coordinated omission): a probe that was late
    because the previous one hung carries that delay."""

    def __init__(self, url: str, interval: float) -> None:
        super().__init__(daemon=True)
        self.url, self.interval = url, interval
        self.stop_event = threading.Event()
        self.results: list[tuple[float, int, str | None, float]] = []

    def run(self) -> None:
        with httpx.Client(timeout=5) as client:
            due = time.monotonic() + self.interval
            while not self.stop_event.wait(max(0.0, due - time.monotonic())):
                started, due = due, due + self.interval
                try:
                    response = client.get(self.url, headers=HOST)
                    code = response.json().get("code") if response.status_code >= 500 else None
                    status = response.status_code
                except (httpx.HTTPError, ValueError):
                    status, code = 0, None
                self.results.append((time.time(), status, code, (time.monotonic() - started) * 1000))

    def finish(self) -> list[tuple[float, int, str | None, float]]:
        self.stop_event.set()
        if self.is_alive():
            self.join()
        return self.results

    def __enter__(self) -> "Prober":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.finish()


RUNNING_LOAD_TOOLS: list[subprocess.Popen[str]] = []


def start_oha(oha: str, url: str, rate: int, seconds: int, concurrency: int) -> subprocess.Popen[str]:
    """`--latency-correction`: with a fixed rate (`-q`) the load tool counts a latency from the moment a request was
    due, not from the moment it was sent, so a stall of the gateway is not hidden by the requests that waited for it
    (coordinated omission). The percentiles of the load tool in the result and in the verdicts are these."""
    proc = subprocess.Popen(
        [oha, "-q", str(rate), "-c", str(concurrency), "-z", f"{seconds}s", "--latency-correction", "--no-tui", "--output-format", "json",
         "-H", "host: api.localhost", url],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    RUNNING_LOAD_TOOLS.append(proc)
    return proc


def finish_oha(proc: subprocess.Popen[str]) -> dict:
    stdout, stderr = proc.communicate()
    if proc in RUNNING_LOAD_TOOLS:
        RUNNING_LOAD_TOOLS.remove(proc)
    return json.loads(stdout) if stdout.strip().startswith("{") else {"stderr": stderr, "returncode": proc.returncode}


def stop_load_tools() -> None:
    """Ends every load tool that is still running (an exception hit while it ran), so none outlives the script."""
    while RUNNING_LOAD_TOOLS:
        proc = RUNNING_LOAD_TOOLS.pop()
        if proc.poll() is None:
            proc.kill()
        proc.communicate()


def client_failures(raw: dict) -> tuple[int, int]:
    """(requests the load tool could not complete, requests it cut off at the end of its time).

    Those it aborted itself at the end of the run ("aborted due to deadline", at most one per connection) are not
    failures of the gateway; everything else in `errorDistribution` (refused or reset connections, timeouts) is."""
    failed = aborted = 0
    for message, count in (raw.get("errorDistribution") or {}).items():
        if "aborted due to deadline" in message:
            aborted += int(count)
        else:
            failed += int(count)
    return failed, aborted


def achieved_rate(raw: dict) -> float | None:
    value = (raw.get("summary") or {}).get("requestsPerSec")
    return None if value is None else float(value)


def latency_ms(raw: dict, key: str) -> float | None:
    value = (raw.get("latencyPercentiles") or {}).get(key)
    return None if value is None else float(value) * 1000


def access_lines(gw: Gateway, offset: int):
    """The access-log lines after `offset`, one at a time: a run of minutes writes a large file."""
    with open(gw.log_path, "rb") as handle:
        handle.seek(offset)
        for raw in handle:
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if isinstance(line, dict):
                yield line


def stage_values(gw: Gateway, offset: int, route: str) -> list[float]:
    """`stage_ms.plugin` of every access-log line of `route` after `offset` (exact, unlike the histogram)."""
    values = []
    for line in access_lines(gw, offset):
        stage = (line.get("stage_ms") or {}).get("plugin")
        if line.get("route_id") == route and stage is not None:
            values.append(float(stage))
    return values


def overloaded_durations(gw: Gateway, offset: int, route: str) -> list[float]:
    """`duration_ms` of the requests of `route` that the gateway refused as overloaded, as the gateway timed them."""
    return [
        float(line["duration_ms"]) for line in access_lines(gw, offset)
        if line.get("route_id") == route and line.get("plugin_error") == "overloaded" and line.get("duration_ms") is not None
    ]


def counter(text: str, name: str, **labels: str) -> float:
    total = 0.0
    for line in text.splitlines():
        if line.startswith(f"gatewayd_{name}") and all(f'{k}="{v}"' in line for k, v in labels.items()):
            total += float(line.rsplit(" ", 1)[1])
    return total


def route_lines(gw: Gateway, offset: int, route: str, expected: float) -> int:
    """The access-log lines of `route` after `offset`, once `expected` of them are there. The log is written by a
    background thread, so the last lines of a run arrive a moment after the last answer; wait for them (up to
    LOG_WAIT_S) and count what is there when the wait ends."""
    deadline = time.monotonic() + LOG_WAIT_S
    while True:
        lines = sum(1 for line in access_lines(gw, offset) if line.get("route_id") == route)
        if lines >= expected or time.monotonic() >= deadline:
            return lines
        time.sleep(0.2)


def report(gw: Gateway, raw: dict, route: str, plugin_id: str | None,
           before: str, after: str, offset: int, trend: list[dict], offered: float) -> dict:
    requests = counter(after, "requests_total", route=route) - counter(before, "requests_total", route=route)
    errors = counter(after, "requests_total", route=route, status_class="5xx") - counter(before, "requests_total", route=route, status_class="5xx")
    failed, aborted = client_failures(raw)
    summary = raw.get("summary") or {}
    out: dict = {
        "oha_ok": "summary" in raw,  # False: the load tool printed no result (it did not start or it crashed)
        "oha_success_rate": summary.get("successRate"),
        "oha_status_codes": raw.get("statusCodeDistribution"),
        "oha_error_distribution": raw.get("errorDistribution"),
        "oha_latency_ms": {key: latency_ms(raw, key) for key in ("p50", "p95", "p99", "p99.9")},
        "oha_latency_correction": True,
        "oha_requests_per_second": summary.get("requestsPerSec"),
        "offered_requests_per_second": offered,
        "oha_client_errors": failed,
        "oha_aborted_at_end": aborted,
        "gateway_requests": requests,
        "gateway_5xx": errors,
        "gateway_error_rate": errors / requests if requests else None,
        # What the gateway answered with 5xx plus what the load tool could not complete, over everything offered.
        "error_rate": (errors + failed) / (requests + failed) if requests + failed else None,
        "access_log_dropped": counter(after, "access_log_dropped_total") - counter(before, "access_log_dropped_total"),
        "access_log_lines": route_lines(gw, offset, route, requests),
        "gateway_build_info": next((line for line in after.splitlines() if line.startswith("gatewayd_build_info")), None),
        "trend": trend,
    }
    if plugin_id:
        stage = stage_values(gw, offset, route)
        diff = delta(buckets(before, "gatewayd_plugin_call_seconds", f'plugin="{plugin_id}"'),
                     buckets(after, "gatewayd_plugin_call_seconds", f'plugin="{plugin_id}"'))
        out["plugin_stage_ms"] = {"lines": len(stage), "p50": percentile(stage, 0.5), "p95": percentile(stage, 0.95), "p99": percentile(stage, 0.99)}
        out["plugin_call_seconds_bucket_bound_ms"] = {"p95": ms(upper_bound(diff, 0.95)), "p99": ms(upper_bound(diff, 0.99))}
        out["plugin_failures"] = counter(after, "plugin_failures_total", route=route) - counter(before, "plugin_failures_total", route=route)
    return out


def sample_verdicts(prefix: str, out: dict) -> dict[str, str]:
    """Whether the sample behind a scenario's numbers is complete: the load tool printed a result, it reached the
    offered rate (at least OFFERED_RATE_FLOOR of it), the access log lost nothing and holds one line per request the
    gateway counted. A scenario that fails one of these has no numbers worth judging."""
    offered, achieved = out.get("offered_requests_per_second"), out.get("oha_requests_per_second")
    requests = out.get("gateway_requests") or 0
    complete = out.get("access_log_dropped") == 0 and requests > 0 and out.get("access_log_lines") == requests
    return {
        f"{prefix}_load_tool_ok": "pass" if out.get("oha_ok") else "fail",
        f"{prefix}_offered_rate_reached": judge(achieved, OFFERED_RATE_FLOOR * offered, below=False) if offered else "not measured",
        f"{prefix}_access_log_complete": "pass" if complete else "fail",
    }


def stage_complete(prefix: str, out: dict) -> dict[str, str]:
    """The plugin-stage verdicts rest on `stage_ms.plugin`, so the sample is complete only when every request the
    gateway counted on the route has a line that carries it. A missing field (renamed, dropped) or a thin sample
    fails here instead of leaving the stage verdicts `not measured` beside sample verdicts that pass."""
    lines, requests = (out.get("plugin_stage_ms") or {}).get("lines"), out.get("gateway_requests") or 0
    return {f"{prefix}_plugin_stage_complete": "pass" if requests > 0 and lines == requests else "fail"}


def judge_outage(probed: bool, failures: int, gateway_5xx: float) -> str:
    """Scenario E has to see the outage: at least one probe or request answered with a failure after the kill.
    Without it the kill did not take effect (or the route is not bound to the server) and a recovery proves nothing.
    `not measured` only when the prober recorded nothing after the kill."""
    if failures > 0 or gateway_5xx > 0:
        return "pass"
    return "fail" if probed else "not measured"


def measure(oha: str, gw: Gateway, server: PluginServer, route: str, plugin_id: str | None, args: argparse.Namespace) -> dict:
    url = f"http://127.0.0.1:{gw.port}/{route}/x"
    if args.warmup:
        finish_oha(start_oha(oha, url, args.rate, args.warmup, args.concurrency))
    before, offset = gw.metrics(), gw.log_path.stat().st_size
    with Sampler(gw, server) as sampler:
        raw = finish_oha(start_oha(oha, url, args.rate, args.duration, args.concurrency))
    return report(gw, raw, route, plugin_id, before, gw.metrics(), offset, sampler.samples, args.rate)


# ---- scenarios ---------------------------------------------------------------------------------------------


class Upstream:
    """`--upstream HOST:PORT`: an existing server, neither started nor stopped here. Otherwise an echo server in a
    process of its own on this host, so that its work is not done by the threads of the load script. The child ends
    when its standard input closes, so it does not outlive a script that was killed."""

    START_TIMEOUT_S = 20

    def __init__(self, external: str | None) -> None:
        self.proc: subprocess.Popen[str] | None = None
        if external:
            self.address = external
            return
        try:
            self.proc = subprocess.Popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            assert self.proc.stdout is not None
            ready, _, _ = select.select([self.proc.stdout], [], [], self.START_TIMEOUT_S)
            line = self.proc.stdout.readline().strip() if ready else ""
            if not line:
                raise RuntimeError("the echo upstream did not report an address")
            self.address = line
        except BaseException:
            self.close()
            raise

    @staticmethod
    def command() -> list[str]:
        return [sys.executable, str(Path(__file__).resolve()), "--serve-echo"]

    def close(self) -> None:
        if self.proc is not None:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            if self.proc.stdout is not None:
                self.proc.stdout.close()
            self.proc = None


def serve_echo() -> int:
    """Child mode of this script: an echo upstream that prints its address and runs until its standard input closes
    (the script that started it ended) or it is terminated."""
    upstream = EchoServer("profile", quiet=True)
    print(upstream.address, flush=True)
    sys.stdin.read()
    return 0


def with_gateway(config_for, args, body):
    """Runs `body(gw, server)` against a fresh upstream, plugin server and gateway. Whatever was started is stopped
    when the body ends and when anything fails on the way (a start that raises, the body, a load tool still
    running); one failing stop does not keep the others from running."""
    with contextlib.ExitStack() as stack:
        stack.callback(stop_load_tools)
        workdir = Path(tempfile.mkdtemp(prefix="zaaf-profile-"))
        stack.callback(shutil.rmtree, workdir, ignore_errors=True)
        upstream = Upstream(args.upstream)
        stack.callback(upstream.close)
        server = PluginServer(max_in_flight=config_for.get("server_max_in_flight", 64))
        stack.callback(server.stop)
        gw = Gateway(gateway_config(free_port(), upstream.address, server.socket, **config_for.get("config", {})), workdir)
        stack.callback(gw.stop)
        return body(gw, server)


def scenarios_abc(args: argparse.Namespace) -> dict:
    def body(gw: Gateway, server: PluginServer) -> dict:
        return {
            "A": measure(args.oha, gw, server, "plain", None, args) if "A" in args.scenarios else None,
            "B": measure(args.oha, gw, server, "noop", "noop", args) if "B" in args.scenarios else None,
            "C": measure(args.oha, gw, server, "work", "work", args) if "C" in args.scenarios else None,
        }

    return with_gateway({}, args, body)


def scenario_d(args: argparse.Namespace) -> dict:
    """Offered load at 2x capacity: 8 in flight and 20 ms of work give 400 requests/s; 800 are offered.

    The answers to refused requests are timed by the gateway (`duration_ms` of the access-log lines that carry
    `plugin_error: overloaded`), not by a client thread of this script, which would add its own scheduling delay.
    The plugin-free control runs for the same time and at the same rate once idle and once alongside the overload."""
    capacity, work_ms, queue_timeout_ms = 400, 20, 5

    def body(gw: Gateway, server: PluginServer) -> dict:
        control_url = f"http://127.0.0.1:{gw.port}/plain/x"
        idle = finish_oha(start_oha(args.oha, control_url, 200, args.duration, 8))
        before, offset = gw.metrics(), gw.log_path.stat().st_size
        with Sampler(gw, server) as sampler:
            loaded = start_oha(args.oha, f"http://127.0.0.1:{gw.port}/work/x", 2 * capacity, args.duration, 64)
            control = start_oha(args.oha, control_url, 200, args.duration, 8)
            loaded_raw, control_raw = finish_oha(loaded), finish_oha(control)
        refused = overloaded_durations(gw, offset, "work")
        out = report(gw, loaded_raw, "work", "work", before, gw.metrics(), offset, sampler.samples, 2 * capacity)
        control_rates = [achieved_rate(idle), achieved_rate(control_raw)]
        out.update({
            "capacity_requests_per_second": capacity,
            "overloaded_answer_ms": {"source": "access log duration_ms", "count": len(refused), "p50": percentile(refused, 0.5), "p99": percentile(refused, 0.99)},
            "control_idle_p99_ms": latency_ms(idle, "p99"),
            "control_under_load_p99_ms": latency_ms(control_raw, "p99"),
        })
        out["verdicts"] = {
            "D_overload_answered_within_queue_timeout_plus_5_ms": judge_overload(refused, queue_timeout_ms + 5),
            "D_control_p99_within_20_percent_of_idle": judge(
                out["control_under_load_p99_ms"],
                (out["control_idle_p99_ms"] or 0) * D_CONTROL_P99_FACTOR) if out["control_idle_p99_ms"] else "not measured",
            **sample_verdicts("D", out),
            "D_control_offered_rate_reached": judge(
                None if None in control_rates else min(control_rates), OFFERED_RATE_FLOOR * 200, below=False),
        }
        if not all("summary" in raw for raw in (idle, loaded_raw, control_raw)):
            out["verdicts"]["D_load_tool_ok"] = "fail"
        return out

    config = {"work_ms": work_ms, "deadline_ms": 200, "max_in_flight": 8, "queue_capacity": 8, "queue_timeout_ms": queue_timeout_ms}
    return with_gateway({"server_max_in_flight": 8, "config": config}, args, body)


def scenario_e(args: argparse.Namespace) -> dict:
    """The server is killed at 30 % of the run and started again `restart_delay` seconds later.

    Verdicts: the gateway answers 200 again (a gateway that never does fails the run), it does so within
    open_ms + restart time + margin, and the GATEWAY process shows no memory or descriptor growth. The numbers of the
    restarted plugin server are reported for information: a fresh process says nothing about leaks."""

    def body(gw: Gateway, server: PluginServer) -> dict:
        url = f"http://127.0.0.1:{gw.port}/noop/x"
        if args.warmup:
            finish_oha(start_oha(args.oha, url, args.rate, args.warmup, args.concurrency))
        before, offset = gw.metrics(), gw.log_path.stat().st_size
        with Sampler(gw, server, 0.5) as sampler, Prober(url, 0.05) as prober:
            load = start_oha(args.oha, url, args.rate, args.duration, args.concurrency)
            time.sleep(args.duration * 0.3)
            killed_at = time.time()
            server.kill()
            time.sleep(args.restart_delay)
            server.start()
            restarted_at = time.time()
            raw = finish_oha(load)
        results, trend = prober.results, sampler.samples
        probes_after_kill = [r for r in results if r[0] >= killed_at]
        failures = [r for r in probes_after_kill if r[1] != 200]
        recoveries = [r[0] for r in results if r[0] >= restarted_at and r[1] == 200]
        recovered_at = min(recoveries) if recoveries else None
        # Failures before the circuit opened wait for the deadline; after that they are answered at once.
        first_failure = min((r[0] for r in failures), default=None)
        opened = [s["t"] for s in trend if s["t"] >= killed_at and s.get("circuit_state") == 2]
        slow = [r[3] for r in failures if not opened or r[0] < min(opened)]
        fast = [r[3] for r in failures if opened and r[0] >= min(opened)]
        before_kill = [s for s in trend if killed_at - E_WINDOW_S <= s["t"] < killed_at]
        after_recovery = [s for s in trend if recovered_at is not None and s["t"] >= recovered_at + E_SETTLE_S]
        out = report(gw, raw, "noop", "noop", before, gw.metrics(), offset, trend, args.rate)
        out.update({
            "killed_at": killed_at, "restarted_at": restarted_at, "restart_delay_s": args.restart_delay,
            "probes_after_kill": len(probes_after_kill),
            "first_failure_after_kill_s": None if first_failure is None else first_failure - killed_at,
            "recovery_from_kill_s": None if recovered_at is None else recovered_at - killed_at,
            "failure_latency_ms": {"before_circuit_open_max": max(slow, default=None), "after_circuit_open_p99": percentile(fast, 0.99)},
            "gateway_rss_bytes_before_after": [median(before_kill, "gateway_rss_bytes"), median(after_recovery, "gateway_rss_bytes")],
            "gateway_open_fds_before_after": [median(before_kill, "gateway_open_fds"), median(after_recovery, "gateway_open_fds")],
            "plugin_server_rss_bytes_before_after_information_only": [median(before_kill, "plugin_rss_bytes"), median(after_recovery, "plugin_rss_bytes")],
            "plugin_server_open_fds_before_after_information_only": [median(before_kill, "plugin_open_fds"), median(after_recovery, "plugin_open_fds")],
            "queue_depth_after_recovery": median(after_recovery, "queue_depth"),
        })
        out["verdicts"] = {
            **judge_recovery(bool(probes_after_kill), out["recovery_from_kill_s"], E_OPEN_MS / 1000 + args.restart_delay + E_RECOVERY_MARGIN_S),
            **gateway_growth(before_kill, after_recovery),
            "E_queue_empty_after_recovery": judge(out["queue_depth_after_recovery"], 0) if after_recovery else "fail",
            "E_outage_observed": judge_outage(bool(probes_after_kill), len(failures), out["gateway_5xx"]),
            **sample_verdicts("E", out),
        }
        return out

    return with_gateway({}, args, body)


# ---- main ----------------------------------------------------------------------------------------------------


def versions(oha: str, results: dict) -> dict:
    def package(name: str) -> str | None:
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            return None

    return {
        "gatewayd": next((r["gateway_build_info"] for r in results.values() if r and r.get("gateway_build_info")), None),
        "oha": subprocess.run([oha, "--version"], capture_output=True, text=True, check=False).stdout.strip(),
        "python": platform.python_version(),
        "grpcio": package("grpcio"),
        "protobuf": package("protobuf"),
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpus": os.cpu_count(),
        "commit": subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True, check=False).stdout.strip(),
    }


def results_upstream(args: argparse.Namespace) -> str:
    return f"external {args.upstream}" if args.upstream else "this host, separate process"


def verdicts_abc(results: dict) -> dict:
    out: dict[str, str] = {}
    a, b, c = results.get("A"), results.get("B"), results.get("C")
    if a:
        out["A_error_rate"] = judge_error_rate(a["error_rate"])
        out.update(sample_verdicts("A", a))
    if b:
        stage = b["plugin_stage_ms"]
        out["B_stage_p95_ms"] = judge(stage["p95"], B_STAGE_P95_MS)
        out["B_stage_p99_ms"] = judge(stage["p99"], B_STAGE_P99_MS)
        out["B_error_rate"] = judge_error_rate(b["error_rate"])
        out.update(sample_verdicts("B", b))
        out.update(stage_complete("B", b))
        if a:
            a99, b99 = a["oha_latency_ms"]["p99"], b["oha_latency_ms"]["p99"]
            out["B_end_to_end_p99_over_A_ms"] = judge(None if a99 is None or b99 is None else b99 - a99, B_E2E_P99_OVER_A_MS)
    if c:
        out["C_stage_p99_ms"] = judge(c["plugin_stage_ms"]["p99"], C_STAGE_P99_MS)
        out["C_error_rate"] = judge_error_rate(c["error_rate"])
        out.update(sample_verdicts("C", c))
        out.update(stage_complete("C", c))
    return out


SAMPLE_CHECKS = ("load_tool_ok", "offered_rate_reached", "access_log_complete")


def required_verdicts(scenarios: str, *, linux: bool) -> set[str]:
    """The verdicts that must read `pass` for the run to exit 0, for the scenarios that were asked for.

    They are the targets of spec section 16 and the completeness of the sample behind each (the load tool, the offered
    rate, the access log, the plugin stage). Scenario B's end-to-end figure is required only when A ran too, since it
    is a difference against A. In E the memory and descriptor growth are required on Linux only: the gateway exports
    those two metrics from /proc, so elsewhere they stay `not measured` and say so. A verdict missing from the run
    counts as not passed."""
    required: set[str] = set()
    for name in scenarios:
        required.update(f"{name}_{check}" for check in SAMPLE_CHECKS)
    if "A" in scenarios:
        required.add("A_error_rate")
    if "B" in scenarios:
        required.update({"B_stage_p95_ms", "B_stage_p99_ms", "B_error_rate", "B_plugin_stage_complete"})
        if "A" in scenarios:
            required.add("B_end_to_end_p99_over_A_ms")
    if "C" in scenarios:
        required.update({"C_stage_p99_ms", "C_error_rate", "C_plugin_stage_complete"})
    if "D" in scenarios:
        required.update({"D_overload_answered_within_queue_timeout_plus_5_ms", "D_control_p99_within_20_percent_of_idle", "D_control_offered_rate_reached"})
    if "E" in scenarios:
        required.update({"E_recovered", "E_recovery_within_open_ms_plus_restart_time", "E_outage_observed", "E_queue_empty_after_recovery"})
        if linux:
            required.update({"E_no_gateway_rss_growth", "E_no_gateway_fd_growth"})
    return required


def exit_status(verdicts: dict[str, str], required: set[str]) -> int:
    """0 only when no verdict failed and every required verdict passed. A required verdict that is `not measured` or
    missing means a target of the spec was never judged (a missing stage field, a load tool without output), and the
    run must not look like a success. Without any passed verdict there is nothing to call a success either."""
    if "fail" in verdicts.values() or "pass" not in verdicts.values():
        return 1
    return 0 if all(verdicts.get(name) == "pass" for name in required) else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)  # required below; the child started by --serve-echo has none
    parser.add_argument("--rate", type=int, default=1000)
    parser.add_argument("--duration", type=int, default=300, help="seconds per scenario")
    parser.add_argument("--warmup", type=int, default=60, help="seconds, scenarios A to C")
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--scenarios", default="ABCDE")
    parser.add_argument("--restart-delay", type=float, default=1.0)
    parser.add_argument("--oha", default="oha")
    parser.add_argument("--upstream", metavar="HOST:PORT", help="an existing upstream; default: an echo server in a separate process here")
    parser.add_argument("--serve-echo", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve_echo:
        return serve_echo()
    if args.output is None:
        parser.error("the following arguments are required: --output")
    if shutil.which(args.oha) is None:
        print(f"error: load generator `{args.oha}` not found; install oha or pass --oha", file=sys.stderr)
        return 2
    if "E" in args.scenarios and args.duration < e_min_duration(args.restart_delay):
        print(
            f"error: scenario E needs --duration of at least {e_min_duration(args.restart_delay)} s with --restart-delay "
            f"{args.restart_delay}: the circuit stays open {E_OPEN_MS // 1000} s after the kill and the gateway is then compared "
            "with itself after it settled; a shorter run cannot show recovery or growth",
            file=sys.stderr,
        )
        return 2
    results: dict = {}
    if set("ABC") & set(args.scenarios):
        results.update(scenarios_abc(args))
    if "D" in args.scenarios:
        results["D"] = scenario_d(args)
    if "E" in args.scenarios:
        results["E"] = scenario_e(args)
    verdicts = verdicts_abc(results)
    for name in "DE":
        verdicts.update((results.get(name) or {}).get("verdicts", {}))
    document = {
        "versions": versions(args.oha, results),
        "profile": {"rate": args.rate, "duration_s": args.duration, "warmup_s": args.warmup, "concurrency": args.concurrency, "scenarios": args.scenarios, "restart_delay_s": args.restart_delay,
                    "latency_correction": True, "offered_rate_floor": OFFERED_RATE_FLOOR},
        "placement": {
            "gateway": "this host, subprocess", "plugin_server": "this host, subprocess", "load_generator": "this host, subprocess",
            "upstream": results_upstream(args),
        },
        "scenarios": results,
        "verdicts": verdicts,
    }
    args.output.write_text(json.dumps(document, indent=2))
    print(json.dumps(verdicts, indent=2))
    required = required_verdicts(args.scenarios, linux=sys.platform.startswith("linux"))
    unjudged = sorted(name for name in required if verdicts.get(name) != "pass" and verdicts.get(name) != "fail")
    if unjudged:
        print(f"required verdicts that were not judged: {', '.join(unjudged)}", file=sys.stderr)
    return exit_status(verdicts, required)


if __name__ == "__main__":
    raise SystemExit(main())
