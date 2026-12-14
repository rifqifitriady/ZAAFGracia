"""Live traffic from gatewayd's `/metrics` (V7): a 5 s poller, a 15-minute ring buffer and rate maths.

Every number comes from two real scrapes. Counter resets (a gateway restart) count the new value as the
increase, like Prometheus `rate()`. Nothing is interpolated between scrapes and nothing is smoothed: a
stretch without scrapes is a gap (`None` points, not counted in the window totals).

V7 metric names used here (checked against `crates/gateway-telemetry/src/metrics.rs`):
  gatewayd_requests_total{route,status_class,error}            counter
  gatewayd_request_duration_seconds_bucket{route,le}           histogram, 0.005 ... 30 s, +Inf
  gatewayd_upstream_response_seconds_bucket{backend,le}        histogram, 0.005 ... 30 s, +Inf
  gatewayd_upstream_responses_total{backend,status_class}      counter; 2xx|3xx|4xx|5xx|error

Backend ratios, from `gatewayd_upstream_responses_total`, `all` being every class in the window:
  ratio_4xx   = 4xx / all
  ratio_5xx   = 5xx / all     an HTTP 5xx the upstream sent; `error` is NOT folded in
  ratio_error = error / all   upstream failures: V7's `error` class counts attempts that produced no response
                              (connect, TLS, timeout or protocol failure, or the total deadline)
Each is `null` only when the backend had no responses in the window, and all three are in the backend's
`series`. Every series (routes and backends) also carries `p95_capped`, a list aligned with `t`: `true` when
that step's p95 lies above the largest finite bucket bound (`p95_ms` is then the bound, a lower bound and not a
measurement), `false` when it does not, `null` where the step is a gap. The window total has its own `p95_capped`.
Routes have `ratio_4xx` and `ratio_5xx` only (their failures are already a 5xx to the client). A
backend that never answers shows `ratio_error` 1, `ratio_5xx` 0 and no latency.
"""

from __future__ import annotations

import asyncio
import ipaddress
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from zaaf_console.metrics_text import MetricsFormatError, Samples, parse

REQUESTS = "gatewayd_requests_total"
ROUTE_DURATION = "gatewayd_request_duration_seconds_bucket"
BACKEND_DURATION = "gatewayd_upstream_response_seconds_bucket"
UPSTREAM_RESPONSES = "gatewayd_upstream_responses_total"
_KEPT = frozenset({REQUESTS, ROUTE_DURATION, BACKEND_DURATION, UPSTREAM_RESPONSES})
INTERVAL_SECONDS = 5.0
RETENTION_SECONDS = 15 * 60
IDLE_STOP_SECONDS = 120.0
FETCH_TIMEOUT = 2.0
FETCH_CAP = 4 * 1024 * 1024
WINDOWS = {"1m": 60, "5m": 300, "15m": 900}
# Two scrapes further apart than this have a missed scrape between them: a gap, not a rate.
GAP_SECONDS = INTERVAL_SECONDS * 2.5


class TrafficUnavailable(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Scrape:
    at: float  # monotonic seconds
    wall_ms: int
    samples: Samples


def increase(previous: float, current: float) -> float:
    """Counter increase between two scrapes; a drop means the counter restarted from zero."""
    return current if current < previous else current - previous


def loopback_target(address: str | None) -> tuple[str, int]:
    """`telemetry.metrics_address` as (host, port), only for a loopback IP literal with a fixed port."""
    if not address:
        raise TrafficUnavailable("telemetry_disabled")
    host, _, port_text = address.rpartition(":")
    host = host.removeprefix("[").removesuffix("]")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raise TrafficUnavailable("metrics_not_loopback") from None
    if not ip.is_loopback:
        raise TrafficUnavailable("metrics_not_loopback")
    # ASCII digits only: str.isdigit() is true for "²" and "٣", and int() would then raise or misread them.
    if not (port_text.isascii() and port_text.isdigit() and len(port_text) <= 5) or not 1 <= int(port_text) <= 65535:
        raise TrafficUnavailable("metrics_port_unknown")  # port 0 lets the OS choose; the console cannot know it
    return str(ip), int(port_text)


async def fetch_metrics(host: str, port: int) -> str:
    """One bounded `GET /metrics`: 2 s for connect and answer together, 4 MiB at most, over a plain socket."""
    try:
        async with asyncio.timeout(FETCH_TIMEOUT):
            return await _fetch(host, port)
    except (OSError, TimeoutError):
        raise TrafficUnavailable("metrics_unreachable") from None


async def _fetch(host: str, port: int) -> str:
    reader, writer = await asyncio.open_connection(host, port)
    try:
        authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        writer.write(f"GET /metrics HTTP/1.1\r\nHost: {authority}\r\nConnection: close\r\n\r\n".encode("ascii"))
        await writer.drain()
        chunks: list[bytes] = []
        total = 0
        while chunk := await reader.read(64 * 1024):
            total += len(chunk)
            if total > FETCH_CAP:
                raise TrafficUnavailable("metrics_too_large")
            chunks.append(chunk)
    finally:
        writer.close()
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    if not head.startswith((b"HTTP/1.1 200", b"HTTP/1.0 200")):
        raise TrafficUnavailable("metrics_unreachable")
    _check_length(head, body)
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        raise TrafficUnavailable("metrics_invalid") from None


def _check_length(head: bytes, body: bytes) -> None:
    """A body shorter than its `Content-Length` was cut off; a cut inside the last number would parse as a
    smaller counter and read as a restart. No header (HTTP/1.0 style) means nothing to compare."""
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            text = value.strip()
            if not (text.isascii() and text.isdigit() and len(text) <= 10) or int(text) != len(body):
                raise TrafficUnavailable("metrics_invalid")


def quantile(q: float, buckets: list[tuple[float, float]]) -> tuple[float | None, bool]:
    """histogram_quantile over cumulative bucket increases, sorted by bound. Returns (seconds, capped):
    linear interpolation inside the bucket that holds the rank; `capped` means the quantile lies above the
    largest finite bound, which is then reported instead of a guess."""
    if not buckets or buckets[-1][1] <= 0 or not any(math.isfinite(bound) for bound, _ in buckets):
        return None, False  # nothing observed, or no finite bound to report
    rank = q * buckets[-1][1]
    previous_bound, previous_count = 0.0, 0.0
    for bound, count in buckets:
        if count >= rank:
            if math.isinf(bound):
                return previous_bound, True
            if count == previous_count:
                return bound, False
            return previous_bound + (bound - previous_bound) * (rank - previous_count) / (count - previous_count), False
        previous_bound, previous_count = bound, count
    return previous_bound, True


_Buckets = dict[float, float]


@dataclass
class _Reading:
    """The four V7 families of one scrape, indexed for lookup."""

    requests: dict[str, dict[tuple[str, str], float]]  # route -> (status_class, error) -> count
    route_buckets: dict[str, _Buckets]  # route -> le -> cumulative count
    upstream: dict[str, dict[str, float]]  # backend -> status_class -> count
    backend_buckets: dict[str, _Buckets]  # backend -> le -> cumulative count


def _bound(text: str) -> float | None:
    try:
        return math.inf if text == "+Inf" else float(text)
    except ValueError:
        return None


def _read(samples: Samples) -> _Reading:
    reading = _Reading({}, {}, {}, {})
    for (name, labels), value in samples.items():
        if name not in _KEPT or not math.isfinite(value):
            continue
        label = dict(labels)
        if name == REQUESTS and "route" in label and "status_class" in label:
            reading.requests.setdefault(label["route"], {})[(label["status_class"], label.get("error", ""))] = value
        elif name == UPSTREAM_RESPONSES and "backend" in label and "status_class" in label:
            reading.upstream.setdefault(label["backend"], {})[label["status_class"]] = value
        elif name in (ROUTE_DURATION, BACKEND_DURATION) and "le" in label:
            key, target = ("route", reading.route_buckets) if name == ROUTE_DURATION else ("backend", reading.backend_buckets)
            bound = _bound(label["le"])
            if key in label and bound is not None:
                target.setdefault(label[key], {})[bound] = value
    return reading


def _bucket_increase(before: dict[str, _Buckets], after: dict[str, _Buckets], key: str) -> list[tuple[float, float]]:
    new, old = after.get(key, {}), before.get(key, {})
    return sorted((bound, increase(old.get(bound, 0.0), value)) for bound, value in new.items())


def _sum_buckets(parts: list[list[tuple[float, float]]]) -> list[tuple[float, float]]:
    merged: dict[float, float] = {}
    for buckets in parts:
        for bound, count in buckets:
            merged[bound] = merged.get(bound, 0.0) + count
    return sorted(merged.items())


def _ratio(part: float, whole: float) -> float | None:
    return None if whole <= 0 else part / whole


def _ms(seconds: float | None) -> float | None:
    return None if seconds is None else seconds * 1000


def _series(*, backend: bool = False) -> dict[str, list[Any]]:
    keys = ["t", "rps", "p95_ms", "p95_capped", "ratio_4xx", "ratio_5xx"] + (["ratio_error"] if backend else [])
    return {key: [] for key in keys}


def _point(series: dict[str, list[Any]], t: int, rps: float | None, p95: float | None, r4: float | None, r5: float | None,
           r_error: float | None = None, capped: bool | None = None) -> None:
    """`capped` is None only for a gap; a measured step is True or False."""
    series["t"].append(t)
    series["rps"].append(rps)
    series["p95_ms"].append(_ms(p95))
    series["p95_capped"].append(capped)
    series["ratio_4xx"].append(r4)
    series["ratio_5xx"].append(r5)
    if "ratio_error" in series:
        series["ratio_error"].append(r_error)


def _route_increase(before: _Reading, after: _Reading, route: str) -> dict[str, float]:
    old = before.requests.get(route, {})
    totals = {"all": 0.0, "4xx": 0.0, "5xx": 0.0}
    for key, value in after.requests.get(route, {}).items():
        step = increase(old.get(key, 0.0), value)
        totals["all"] += step
        if key[0] in ("4xx", "5xx"):
            totals[key[0]] += step
    return totals


def _backend_increase(before: _Reading, after: _Reading, backend: str) -> dict[str, float]:
    old = before.upstream.get(backend, {})
    totals = {"all": 0.0, "4xx": 0.0, "5xx": 0.0, "error": 0.0}
    for status_class, value in after.upstream.get(backend, {}).items():
        step = increase(old.get(status_class, 0.0), value)
        totals["all"] += step
        if status_class in ("4xx", "5xx", "error"):  # `error` is an upstream failure, kept apart from a real 5xx
            totals[status_class] += step
    return totals


def summarise(scrapes: list[Scrape], window_s: int, max_gap: float = GAP_SECONDS) -> dict[str, Any]:
    """Window totals and per-step series for routes and backends from consecutive scrapes."""
    if len(scrapes) < 2:
        return {"available": False, "reason": "warming_up"}
    newest = scrapes[-1].at
    kept = [s for s in scrapes if newest - s.at <= window_s + 0.5]
    if len(kept) < 2:
        kept = scrapes[-2:]
    readings = [_read(s.samples) for s in kept]
    steps = [(readings[i], readings[i + 1], kept[i + 1].at - kept[i].at, kept[i + 1].wall_ms) for i in range(len(kept) - 1)]
    live = [step for step in steps if 0 < step[2] <= max_gap]  # a gap or a clock that did not move is not a rate
    if not live:
        return {"available": False, "reason": "warming_up"}
    elapsed = sum(step[2] for step in live)

    route_names = sorted({r for reading in readings[1:] for r in reading.requests})
    backend_names = sorted({b for reading in readings[1:] for b in (*reading.upstream, *reading.backend_buckets)})
    route_series = {name: _series() for name in route_names}
    backend_series = {name: _series(backend=True) for name in backend_names}
    route_totals = {name: {"all": 0.0, "4xx": 0.0, "5xx": 0.0} for name in route_names}
    backend_totals = {name: {"all": 0.0, "4xx": 0.0, "5xx": 0.0, "error": 0.0} for name in backend_names}
    route_parts: dict[str, list[list[tuple[float, float]]]] = {name: [] for name in route_names}
    backend_parts: dict[str, list[list[tuple[float, float]]]] = {name: [] for name in backend_names}

    for before, after, dt, wall_ms in steps:
        counted = 0 < dt <= max_gap
        for name in route_names:
            if not counted or name not in after.requests:
                _point(route_series[name], wall_ms, None, None, None, None)
                continue
            inc = _route_increase(before, after, name)
            buckets = _bucket_increase(before.route_buckets, after.route_buckets, name)
            p95, step_capped = quantile(0.95, buckets)
            _point(route_series[name], wall_ms, inc["all"] / dt, p95, _ratio(inc["4xx"], inc["all"]), _ratio(inc["5xx"], inc["all"]),
                   capped=step_capped)
            for key, value in inc.items():
                route_totals[name][key] += value
            route_parts[name].append(buckets)
        for name in backend_names:
            if not counted or (name not in after.upstream and name not in after.backend_buckets):
                _point(backend_series[name], wall_ms, None, None, None, None)
                continue
            buckets = _bucket_increase(before.backend_buckets, after.backend_buckets, name)
            p95, step_capped = quantile(0.95, buckets)
            if name in after.upstream:
                inc = _backend_increase(before, after, name)
                _point(backend_series[name], wall_ms, inc["all"] / dt, p95, _ratio(inc["4xx"], inc["all"]),
                       _ratio(inc["5xx"], inc["all"]), _ratio(inc["error"], inc["all"]), step_capped)
                for key, value in inc.items():
                    backend_totals[name][key] += value
            else:  # latency only: without outcome counters there is no honest rate or ratio
                _point(backend_series[name], wall_ms, None, p95, None, None, capped=step_capped)
            backend_parts[name].append(buckets)

    route_rows = []
    for name in route_names:
        total = route_totals[name]
        p95, capped = quantile(0.95, _sum_buckets(route_parts[name]))
        route_rows.append({
            "route_id": name, "rps": total["all"] / elapsed,
            "ratio_4xx": _ratio(total["4xx"], total["all"]), "ratio_5xx": _ratio(total["5xx"], total["all"]),
            "p95_ms": _ms(p95), "p95_capped": capped, "series": route_series[name],
        })
    backend_rows = []
    for name in backend_names:
        total = backend_totals[name]
        p95, capped = quantile(0.95, _sum_buckets(backend_parts[name]))
        has_outcomes = any(name in reading.upstream for reading in readings[1:])
        backend_rows.append({
            "backend_id": name, "rps": total["all"] / elapsed if has_outcomes else None,
            "ratio_4xx": _ratio(total["4xx"], total["all"]), "ratio_5xx": _ratio(total["5xx"], total["all"]),
            "ratio_error": _ratio(total["error"], total["all"]),
            "p95_ms": _ms(p95), "p95_capped": capped, "series": backend_series[name],
        })
    return {
        "available": True, "reason": None, "window_s": window_s, "step_s": INTERVAL_SECONDS,
        "from_ms": kept[0].wall_ms, "to_ms": kept[-1].wall_ms, "routes": route_rows, "backends": backend_rows,
    }


def _parse_kept(text: str) -> Samples:
    """Parses the answer and keeps only the families the maths reads (a 15-minute buffer of everything would
    be needlessly large)."""
    return {key: value for key, value in parse(text).items() if key[0] in _KEPT}


class TrafficCollector:
    """Scrapes while someone is looking (a request in the last 2 minutes), keeps 15 minutes of scrapes.

    Parsing and the rate maths run in a worker thread, so a large answer never stalls the event loop."""

    def __init__(
        self,
        address: Callable[[], str | None],
        *,
        fetch: Callable[[str, int], Awaitable[str]] = fetch_metrics,
        interval: float = INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        refresh: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        """`address` gives the metrics address to read, or raises `TrafficUnavailable` when it is not known.
        `refresh`, when given, runs before each look so that `address` is current (apply mode passes the
        runtime snapshot, which notes the configuration gatewayd runs); its errors are not the look's."""
        self._address = address
        self._refresh = refresh
        self._fetch = fetch
        self._interval = interval
        self._clock = clock
        self._wall = wall
        self._scrapes: deque[Scrape] = deque(maxlen=int(RETENTION_SECONDS / INTERVAL_SECONDS) + 1)
        self._target: tuple[str, int] | None = None
        self._reason: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._inflight: asyncio.Task[None] | None = None
        self._attempt_at: float | None = None  # when the last scrape, good or bad, finished
        self._demand_at = 0.0

    def _retarget(self) -> tuple[str, int]:
        target = loopback_target(self._address())
        if target != self._target:
            self._scrapes.clear()  # a different endpoint is a different counter set
            self._attempt_at = None
            self._target = target
        return target

    async def scrape_once(self) -> None:
        """One scrape. Callers that arrive while one is in flight share it, so scrapes never overlap: no
        two answers a few milliseconds apart (a meaningless step) and no append in the wrong order."""
        if self._inflight is None or self._inflight.done():
            self._inflight = asyncio.get_running_loop().create_task(self._scrape())
        await asyncio.shield(self._inflight)  # a caller that goes away does not cancel the shared scrape

    async def _scrape(self) -> None:
        try:
            target = self._retarget()
        except TrafficUnavailable:
            # No address to read is not an attempt. `summary` says why from the address itself, so this
            # reason is not stored: it would outlive the address coming back (U3c I4).
            return
        try:
            await self._scrape_unguarded(target)
        finally:
            self._attempt_at = self._clock()

    async def _scrape_unguarded(self, target: tuple[str, int]) -> None:
        try:
            text = await self._fetch(*target)
            at, wall_ms = self._clock(), int(self._wall() * 1000)  # when the answer arrived, before parsing
            samples = await asyncio.to_thread(_parse_kept, text)
        except TrafficUnavailable as error:
            self._reason = error.reason
            return
        except OSError:
            self._reason = "metrics_unreachable"
            return
        except MetricsFormatError:
            self._reason = "metrics_invalid"
            return
        if self._target != target:  # the address changed while this answer was on its way
            return
        self._reason = None
        self._store(Scrape(at, wall_ms, samples))

    def _store(self, scrape: Scrape) -> None:
        """Appends in scrape-time order. An older or duplicate scrape is dropped: kept, it would make
        counters look as if they had dropped, which `increase` reads as a restart (a spike)."""
        if self._scrapes and scrape.at <= self._scrapes[-1].at:
            return
        self._scrapes.append(scrape)

    def _ensure_running(self) -> bool:
        """Notes that someone is looking and starts the poller; returns whether it was already running."""
        self._demand_at = self._clock()
        running = self._task is not None and not self._task.done()
        if not running:
            self._task = asyncio.get_running_loop().create_task(self._run())
        return running

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            if self._clock() - self._demand_at >= IDLE_STOP_SECONDS:
                return
            await self.scrape_once()

    async def summary(self, window: str) -> dict[str, Any]:
        window_s = WINDOWS[window]
        if self._refresh is not None:
            try:
                await self._refresh()
            except Exception:  # noqa: BLE001 - `address` then answers from what it last knew, or says why not
                pass
        try:
            self._retarget()
        except TrafficUnavailable as error:
            return {"available": False, "reason": error.reason}
        was_running = self._ensure_running()
        now = self._clock()
        stale = not was_running and bool(self._scrapes) and now - self._scrapes[-1].at >= self._interval
        recent = self._attempt_at is not None and now - self._attempt_at < self._interval / 2
        if (not self._scrapes or stale) and not recent:
            # First look, a new endpoint, or a look after idle: answer from a fresh scrape. Not when an attempt
            # (good or bad) has just finished: an unreachable endpoint is not redialled by every browser poll.
            await self.scrape_once()
        if self._reason is not None:
            return {"available": False, "reason": self._reason}
        return await asyncio.to_thread(summarise, list(self._scrapes), window_s)

    async def stop(self) -> None:
        for task in (self._task, self._inflight):
            if task is not None:
                task.cancel()
        for task in (self._task, self._inflight):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutting down: nothing to report
                    pass
