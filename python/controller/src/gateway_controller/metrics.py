"""A small Prometheus text registry (K1 design section 15).

Every label is a closed set or a configured name. A value outside a declared closed set is recorded
as `other`, so a bug can never create an unbounded series, and the registry keeps its series under
`MAX_SERIES` (the node's own cap): a new series beyond it is dropped and counted.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping

MAX_SERIES = 1024
DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
Labels = tuple[tuple[str, str], ...]


def _number(value: float) -> str:
    """A sample value in full precision: integers as integers (a counter past 999,999 must not be
    rounded to six digits), other values as the shortest text that reads back as the same float."""
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Family:
    def __init__(self, registry: Registry, name: str, kind: str, help_: str, labels: tuple[str, ...], closed: Mapping[str, Iterable[str]] | None) -> None:
        self.registry = registry
        self.name = name
        self.kind = kind
        self.help = help_
        self.label_names = labels
        self.closed = {key: frozenset(values) for key, values in (closed or {}).items()}
        self.values: dict[Labels, float] = {}
        self.histograms: dict[Labels, tuple[list[int], float, int]] = {}
        self.buckets: tuple[float, ...] = DEFAULT_BUCKETS

    def _key(self, labels: Mapping[str, str]) -> Labels | None:
        if set(labels) != set(self.label_names):
            raise TypeError(f"{self.name}: labels must be exactly {self.label_names}")
        pairs: list[tuple[str, str]] = []
        for name in self.label_names:
            value = str(labels[name])
            allowed = self.closed.get(name)
            pairs.append((name, value if allowed is None or value in allowed else "other"))
        key = tuple(pairs)
        if key not in self.values and key not in self.histograms and self.registry.series_count() >= MAX_SERIES:
            self.registry.series_dropped += 1
            return None
        return key

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        with self.registry.lock:
            key = self._key(labels)
            if key is not None:
                self.values[key] = self.values.get(key, 0.0) + amount

    def set(self, value: float, **labels: str) -> None:
        with self.registry.lock:
            key = self._key(labels)
            if key is not None:
                self.values[key] = float(value)

    def remove(self, **labels: str) -> None:
        with self.registry.lock:
            key = self._key(labels)
            if key is not None:
                self.values.pop(key, None)

    def observe(self, value: float, **labels: str) -> None:
        with self.registry.lock:
            key = self._key(labels)
            if key is None:
                return
            counts, total, count = self.histograms.get(key, ([0] * len(self.buckets), 0.0, 0))
            for index, bound in enumerate(self.buckets):
                if value <= bound:
                    counts[index] += 1
            self.histograms[key] = (counts, total + value, count + 1)

    def render(self) -> list[str]:
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} {self.kind}"]

        def fmt(labels: Labels, extra: tuple[tuple[str, str], ...] = ()) -> str:
            pairs = [*labels, *extra]
            return "{" + ",".join(f'{k}="{_escape(v)}"' for k, v in pairs) + "}" if pairs else ""

        if self.kind == "histogram":
            for labels, (counts, total, count) in sorted(self.histograms.items()):
                for bound, cumulative in zip(self.buckets, counts, strict=True):
                    lines.append(f"{self.name}_bucket{fmt(labels, (('le', repr(bound)),))} {cumulative}")
                lines.append(f"{self.name}_bucket{fmt(labels, (('le', '+Inf'),))} {count}")
                lines.append(f"{self.name}_sum{fmt(labels)} {_number(total)}")
                lines.append(f"{self.name}_count{fmt(labels)} {count}")
        else:
            for labels, value in sorted(self.values.items()):
                lines.append(f"{self.name}{fmt(labels)} {_number(value)}")
        return lines


class Registry:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.families: dict[str, Family] = {}
        self.series_dropped = 0

    def _add(self, name: str, kind: str, help_: str, labels: tuple[str, ...], closed: Mapping[str, Iterable[str]] | None) -> Family:
        if name in self.families:
            raise ValueError(f"metric registered twice: {name}")
        family = Family(self, name, kind, help_, labels, closed)
        self.families[name] = family
        return family

    def counter(self, name: str, help_: str, labels: tuple[str, ...] = (), closed: Mapping[str, Iterable[str]] | None = None) -> Family:
        return self._add(name, "counter", help_, labels, closed)

    def gauge(self, name: str, help_: str, labels: tuple[str, ...] = (), closed: Mapping[str, Iterable[str]] | None = None) -> Family:
        return self._add(name, "gauge", help_, labels, closed)

    def histogram(self, name: str, help_: str, labels: tuple[str, ...] = (), closed: Mapping[str, Iterable[str]] | None = None) -> Family:
        return self._add(name, "histogram", help_, labels, closed)

    def series_count(self) -> int:
        return sum(len(f.values) + len(f.histograms) for f in self.families.values())

    def render(self) -> str:
        with self.lock:
            lines: list[str] = []
            for name in sorted(self.families):
                lines.extend(self.families[name].render())
            return "\n".join(lines) + "\n"


RESOURCES = ("gatewayclasses", "gateways", "pods")
WATCH_REASONS = ("timeout", "eof", "gone", "requested", "stall", "error", "unavailable")
RECONCILE_ERRORS = ("exception", "check_failed", "ledger_unavailable", "secret_unavailable", "status_conflict", "validator_unavailable", "other")
SOURCE_REASONS = (
    "not_leading",
    "lease_stale",
    "informers_not_synced",
    "crd_missing",
    "api_unreachable",
    "ledger_unavailable",
    "validator_unavailable",
    "informer_overflow",
    "config_invalid",
)
LEDGER_TRIGGERS = ("hello", "conflict", "nack")
SECRET_RESULTS = ("ok", "missing", "forbidden", "invalid", "too_large", "unavailable")
STREAM_CODES = (
    "identity_invalid",
    "not_leader",
    "source_unhealthy",
    "node_not_registered",
    "node_id_mismatch",
    "hello_required",
    "hello_timeout",
    "shutting_down",
    "too_many_streams",
)
APPLY_STATUS = ("ack", "nack")
APPLY_CODES = (
    "none",
    "RESTART_REQUIRED",
    "RELOAD_BUSY",
    "PREPARE_TIMEOUT",
    "NOT_READY",
    "CREDENTIALS_PENDING",  # a temporary NACK; the Kubernetes source holds no key sets, so no node sends it here today
    "EPOCH_STALE",
    "GENERATION_STALE",
    "GENERATION_CONFLICT",
    "SOURCE_CHANGED",
    "SOURCE_KIND_MISMATCH",
    "CAPABILITY_MISSING",
    "SECRET_INVALID",
    "TLS_INVALID",
    "ENVELOPE_INVALID",
    "INVALID_VALUE",
    "SCHEMA_VIOLATION",
    "OTHER",
)
STATUS_KINDS = ("GatewayClass", "Gateway")
STATUS_RESULTS = ("written", "unchanged", "skipped", "conflict", "error")


class ControllerMetrics:
    """The families of the controller (design section 15): the informers, the ledger, the streams and the status."""

    def __init__(self, version: str) -> None:
        r = self.registry = Registry()
        self.info = r.gauge(
            "gateway_controller_info", "Build information and the version of the node check program; the value is always 1.", ("version", "gatewayd_version")
        )
        self._version = version
        self._gatewayd_version = "unknown"  # until the check program answers `--version`
        self.leader = r.gauge("gateway_controller_leader", "1 while this replica holds the Lease and leads.")
        self.leader_releases = r.counter("gateway_controller_leader_releases_total", "Leases released on shutdown.")
        self.informer_synced = r.gauge("gateway_controller_informer_synced", "1 while the informer's store is current.", ("resource",), {"resource": RESOURCES})
        self.informer_objects = r.gauge("gateway_controller_informer_objects", "Objects in the informer store.", ("resource",), {"resource": RESOURCES})
        self.informer_overflow = r.gauge(
            "gateway_controller_informer_overflow_objects", "Objects over the store cap that were not stored.", ("resource",), {"resource": RESOURCES}
        )
        self.foreign_gateways = r.gauge("gateway_controller_foreign_gateways", "Gateways of another class: counted, never stored.")
        self.watch_restarts = r.counter(
            "gateway_controller_watch_restarts_total", "Watches that ended and were restarted.", ("resource", "reason"), {"resource": RESOURCES, "reason": WATCH_REASONS}
        )
        self.relists = r.counter("gateway_controller_relists_total", "Full lists after the first.", ("resource",), {"resource": RESOURCES})
        self.queue_depth = r.gauge("gateway_controller_queue_depth", "Keys waiting, delayed or being processed.")
        self.queue_retries = r.counter("gateway_controller_queue_retries_total", "Rate-limited re-enqueues after a failure.")
        self.queue_dropped = r.counter("gateway_controller_queue_dropped_total", "Keys refused because the queue was at its cap.")
        self.reconcile_seconds = r.histogram("gateway_controller_reconcile_duration_seconds", "Time of one reconcile call.")
        self.reconcile_errors = r.counter("gateway_controller_reconcile_errors_total", "Failed reconciles.", ("reason",), {"reason": RECONCILE_ERRORS})
        self.source_healthy = r.gauge("gateway_controller_source_healthy", "1 while the source is healthy and streams are served (design 11.3).")
        self.source_unhealthy_reason = r.gauge(
            "gateway_controller_source_unhealthy_reason", "1 for each reason the source is unhealthy now.", ("reason",), {"reason": SOURCE_REASONS}
        )
        self.ledger_cas_conflicts = r.counter("gateway_controller_ledger_cas_conflicts_total", "Ledger updates that lost to another writer.")
        self.ledger_behind_nodes = r.counter(
            "gateway_controller_ledger_behind_nodes_total", "Times the ledger was found behind the nodes.", ("trigger",), {"trigger": LEDGER_TRIGGERS}
        )
        self.secret_reads = r.counter("gateway_controller_secret_reads_total", "Reads of a named TLS Secret.", ("result",), {"result": SECRET_RESULTS})
        self.tls_secrets_loaded = r.gauge("gateway_controller_tls_secrets_loaded", "TLS Secrets held in memory, all sets together.")
        self.snapshots_installed = r.counter("gateway_controller_snapshots_installed_total", "Snapshots made available to the streams.")
        self.streams_open = r.gauge("gateway_controller_streams_open", "Node streams open now.")
        self.streams_refused = r.counter("gateway_controller_streams_refused_total", "Streams refused at connect.", ("code",), {"code": STREAM_CODES})
        self.apply_results = r.counter(
            "gateway_controller_apply_results_total", "ApplyResults received from nodes.", ("status", "code"), {"status": APPLY_STATUS, "code": APPLY_CODES}
        )
        self.status_writes = r.counter(
            "gateway_controller_status_writes_total", "Status patches.", ("kind", "result"), {"kind": STATUS_KINDS, "result": STATUS_RESULTS}
        )
        self.ownership_conflicts = r.counter("gateway_controller_ownership_conflicts_total", "GatewayClasses claimed by another installation.")
        self.node_superseded = r.counter("gateway_controller_node_superseded_total", "Streams replaced by a newer one of the same node id.")
        self.sets = r.gauge("gateway_controller_sets", "Sets the controller serves.")
        self.set_generation = r.gauge("gateway_controller_set_generation", "The ledger generation of a set, by Gateway namespace/name.", ("set",))
        self.set_ready_nodes = r.gauge("gateway_controller_set_nodes_current", "Connected nodes whose active revision is the current one.", ("set",))
        self.series_dropped = r.counter("gateway_controller_series_dropped_total", "New series refused at the series cap.")
        self.info.set(1, version=version, gatewayd_version=self._gatewayd_version)

    def set_gatewayd_version(self, gatewayd_version: str) -> None:
        """Puts the check program's version (as `--version` printed it, checked by `validate.VERSION_RE`) on the info
        series; the series of the previous version is removed, so there is always one."""
        if gatewayd_version == self._gatewayd_version:
            return
        self.info.remove(version=self._version, gatewayd_version=self._gatewayd_version)
        self._gatewayd_version = gatewayd_version
        self.info.set(1, version=self._version, gatewayd_version=gatewayd_version)

    def render(self) -> str:
        self.series_dropped.values[()] = float(self.registry.series_dropped)
        return self.registry.render()
