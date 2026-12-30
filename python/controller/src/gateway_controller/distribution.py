"""The controller's side of the distributor core (K1 design 4.3, 11 and 12).

One object, `Distribution`, answers the core's four host interfaces: it is the `SnapshotSource` (the
set's current snapshot), the `NodeRegistry` (a live data-plane pod), the `StatusSink` (what each node
reports, kept in memory) and the `SourceGate` (leading and healthy), plus the `SecretProvider` that
opens the in-memory values of a snapshot's pins.

Two rules in this file are about what a node must never receive:

* While the Lease is not held, or the source is unhealthy, nothing is offered, and `halt` takes back
  what is already queued for a stream (the offered, waiting and retry snapshots) in the same
  synchronous step that closes the streams. The core reads its gate when a stream is accepted, at
  each heartbeat tick and before every snapshot it offers, sends or sends again, so no snapshot
  leaves a replica whose gate is closed; `halt` adds what the gate alone does not do: idle streams
  are closed at once, not at their next tick, and nothing queued for them is kept.
* A view belongs to the leader term in which it was installed. `install` refuses to store while the
  replica does not serve, and a reconcile pass that started in an earlier term (it read `term` before
  its first await) is refused when it finishes, so a late pass can never put an old term's snapshot
  where the next term would serve it. `forget_view` ends the term.
* The ACK state is only what nodes reported: `Programmed` is never derived from a snapshot having
  been built or sent.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import grpc
from gateway_distributor.codes import TEMPORARY_NACK_CODES
from gateway_distributor.errors import SourceError
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.server import DistributorCore, ListenConfig
from gateway_distributor.sessions import Session, SessionRegistry, revision_of
from gateway_distributor.snapshot import PinnedSecret, PinRef, SecretOpenError, SetSnapshot

from gateway_controller.ledger import Ledger, Revision
from gateway_controller.logs import log
from gateway_controller.metrics import APPLY_CODES, ControllerMetrics
from gateway_controller.ownership import Overflow, PodAuthorization
from gateway_controller.settings import Settings
from gateway_controller.tls_secrets import HeldPin
from gateway_controller.validate import CODE_RE, MAX_ERRORS

SOURCE_PREFIX = "kubernetes"
LEASE_FRESH_SECONDS = 15.0  # design 11.3: the Lease was renewed within this
INFORMER_GRACE_SECONDS = 15.0  # an informer may be unsynced this long (a quick relist) before the source is unhealthy
ACK_GRACE_SECONDS = 30.0  # design 12: after a leader change the conditions are left alone while nodes report
STALE_CODES = frozenset({"EPOCH_STALE", "GENERATION_STALE", "GENERATION_CONFLICT"})
RESTART_REQUIRED = "RESTART_REQUIRED"
MAX_NACK_CODES = MAX_ERRORS  # distinct codes kept from one NACK; the same bound as the node check's findings
UNKNOWN_CODE = "UNKNOWN"  # what a code outside `validate.CODE_RE` (or one dropped by the count cap) becomes


# -- source health ------------------------------------------------------------------------------------


def source_reasons(
    *,
    leading: bool,
    lease_age: float,
    informers: Iterable[Any],
    ledger_ok: bool,
    validator_ok: bool,
    config_valid: bool = True,
) -> list[str]:
    """Why the source is not healthy now (design 11.3), from the closed set `metrics.SOURCE_REASONS`; an
    empty list is healthy. `informers` are objects with `name`, `synced`, `ever_synced`, `failure`,
    `overflow` and `unsynced_for()`."""
    reasons: set[str] = set()
    if not leading:
        reasons.add("not_leading")
    if lease_age > LEASE_FRESH_SECONDS:
        reasons.add("lease_stale")
    for informer in informers:
        if informer.failure in ("crd_missing", "crd_version_unsupported"):
            reasons.add("crd_missing")
        elif informer.failure in ("api_unreachable", "rbac_denied", "unauthorized"):
            reasons.add("api_unreachable")
        if not informer.synced and (not informer.ever_synced or informer.unsynced_for() > INFORMER_GRACE_SECONDS):
            reasons.add("informers_not_synced")
        if informer.name == "pods" and informer.overflow:
            reasons.add("informer_overflow")
    if not ledger_ok:
        reasons.add("ledger_unavailable")
    if not validator_ok:
        reasons.add("validator_unavailable")
    if not config_valid:
        reasons.add("config_invalid")
    return sorted(reasons)


# -- what nodes report ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Nack:
    epoch: int
    generation: int
    codes: tuple[str, ...]

    @property
    def permanent(self) -> bool:
        return bool(self.codes) and not all(code in TEMPORARY_NACK_CODES or code == RESTART_REQUIRED for code in self.codes)

    @property
    def restart_required(self) -> bool:
        return RESTART_REQUIRED in self.codes


def bounded_codes(codes: Iterable[str]) -> tuple[str, ...]:
    """The error codes of a node's NACK, bounded before they are stored or reach a status message. A node
    chooses these strings, so each must match `validate.CODE_RE` (an upper-case word of at most 64
    characters) or it becomes `UNKNOWN`; duplicates are merged; at most `MAX_NACK_CODES` are kept, and a
    NACK with more distinct codes ends in `UNKNOWN`, so the dropped codes are never taken for temporary."""
    kept: list[str] = []
    for raw in codes:
        code = raw if CODE_RE.fullmatch(raw) else UNKNOWN_CODE
        if code in kept:
            continue
        if len(kept) == MAX_NACK_CODES:
            kept[-1] = UNKNOWN_CODE  # no scan of the rest: one more distinct code is all it takes
            break
        kept.append(code)
    return tuple(dict.fromkeys(kept))


@dataclass
class NodeState:
    set_id: UUID
    session: Session
    capabilities: frozenset[str]
    active: Revision | None = None
    missing: tuple[str, ...] = ()
    held: str | None = None
    nack: Nack | None = None


@dataclass(frozen=True)
class SetReport:
    """What the leader knows about the nodes of one set, for the Gateway's `Programmed` condition."""

    connected: int
    current: int  # connected nodes whose active revision is the current one
    missing: tuple[str, ...]  # capability names some connected node lacks for the current snapshot
    nack: Nack | None  # a NACK of the current revision (the permanent one wins)


def _revision_text(snapshot: SetSnapshot) -> Revision:
    return Revision(snapshot.epoch, snapshot.generation, snapshot.sha256.hex())


@dataclass(frozen=True)
class ServedView:
    """A `SetView`: every node of the set is offered the same snapshot."""

    set_id: UUID
    snapshot: SetSnapshot

    def desired(self, node_id: str) -> SetSnapshot | None:
        return self.snapshot


# -- the host ---------------------------------------------------------------------------------------------


class Distribution:
    def __init__(
        self,
        settings: Settings,
        pods: PodAuthorization,
        ledger: Ledger,
        metrics: ControllerMetrics,
        *,
        leading: Callable[[], bool],
        reasons: Callable[[], list[str]],
        on_change: Callable[[UUID], None] = lambda set_id: None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.sessions = SessionRegistry()
        self._pods = pods
        self._ledger = ledger
        self._metrics = metrics
        self._leading = leading
        self._reasons = reasons
        self._on_change = on_change
        self._clock = clock
        self._views: dict[UUID, ServedView] = {}
        self._nodes: dict[str, NodeState] = {}
        self._led_since: float | None = None
        self._term = 0

    @property
    def term(self) -> int:
        """The leader term; `forget_view` ends it. A reconcile pass reads it before its first await and
        hands it to `install`, which refuses a snapshot built in an earlier term."""
        return self._term

    # -- SourceGate -----------------------------------------------------------------------------------------

    def leading(self) -> bool:
        """True while this replica holds the Lease, whether or not the ledger is loaded."""
        return self._leading()

    def serving(self) -> bool:
        return self._leading() and self._ledger.loaded

    def healthy(self) -> bool:
        return not self._reasons()

    def _open(self) -> bool:
        return self.serving() and self.healthy()

    def start_leading(self) -> None:
        self._led_since = self._clock()

    def in_grace(self) -> bool:
        """True for 30 s after this replica became leader (design 12)."""
        return self._led_since is not None and self._clock() - self._led_since < ACK_GRACE_SECONDS

    # -- SnapshotSource -------------------------------------------------------------------------------------

    async def current(self, set_id: UUID) -> ServedView | None:
        return self._views.get(set_id) if self._open() else None

    # -- what the controller does with the core --------------------------------------------------------------------------

    def install(self, snapshot: SetSnapshot, *, term: int) -> bool:
        """Makes `snapshot` the set's current one and offers it to the open streams. Nothing is offered
        unless this replica leads and the source is healthy; returns whether it was offered.

        A view is kept only by a replica that serves, and only in the term it was built in: while the
        Lease is not held or the ledger is not loaded, and when `term` is no longer the current term, the
        snapshot is refused and not stored, so the next term never starts from an old one. `term` is
        required: the reconcile worker reads `Distribution.term` before its first await and passes it
        here, because a pass that finishes after a re-election finds `serving()` true again and only the
        term tells it apart. An unhealthy source still stores it (the same term, taken from the
        informers again when it recovers) but offers nothing."""
        if not self.serving() or term != self._term:
            log("snapshot_refused", level="warn", set_id=snapshot.set_id, epoch=snapshot.epoch, generation=snapshot.generation)
            return False
        previous = self._views.get(snapshot.set_id)
        view = ServedView(snapshot.set_id, snapshot)
        self._views[snapshot.set_id] = view
        if previous is None or previous.snapshot.key != snapshot.key:
            self._metrics.snapshots_installed.inc()
        log("snapshot_installed", set_id=snapshot.set_id, epoch=snapshot.epoch, generation=snapshot.generation, healthy=self._open())
        if not self._open():
            return False
        self.sessions.offer(view)
        return True

    def uninstall(self, set_id: UUID) -> None:
        """The set no longer has a snapshot to send; nodes keep running what they have."""
        if self._views.pop(set_id, None) is not None:
            self.sessions.retract(set_id, None)

    def installed(self, set_id: UUID) -> SetSnapshot | None:
        view = self._views.get(set_id)
        return view.snapshot if view is not None else None

    def halt(self, code: str) -> None:
        """Stops sending, in one synchronous step: what is queued for each stream (offered, waiting and
        retry snapshots) is dropped and the streams are closed with `UNAVAILABLE <code>`. Called when the
        Lease is lost and when the source turns unhealthy. The core's stream loop takes an offer only
        through `take_offer`, so a dropped offer is never written."""
        for session in list(self.sessions.by_node.values()):
            session.offered = None
            session.waiting = None
            session.reset_retry()
        self.sessions.close_all(grpc.StatusCode.UNAVAILABLE, code)

    def close_set(self, set_id: UUID) -> int:
        """The set's Gateway is gone or no longer served: what is queued for its streams is dropped and the nodes
        are told they are not registered, in one synchronous step. Returns how many streams were closed."""
        closed = 0
        for session in list(self.sessions.by_node.values()):
            if session.set_id == set_id:
                session.offered = None
                session.waiting = None
                session.reset_retry()
                session.close(grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
                closed += 1
        return closed

    def forget_view(self) -> None:
        """A replica that stops leading drops its views and ends the term: a later leader term rebuilds
        them from the informers and the ledger, and a pass of this term that is still running is refused
        by `install`. Call `halt` first, so no open stream outlives the views."""
        self._term += 1
        self._views.clear()
        self._nodes.clear()
        self._led_since = None

    def recheck_nodes(self, core: DistributorCore) -> None:
        """Closes the streams of nodes that are no longer authorized (a pod was deleted or relabelled).
        The sessions are captured before the lookup, as the core requires."""
        streams = list(self.sessions.by_node.values())
        registered: dict[str, UUID] = {}
        for session in streams:
            try:
                set_id = self._pods.lookup(session.node_id)
            except Overflow:
                return  # an informer that cannot be trusted revokes nobody
            if set_id is not None:
                registered[session.node_id] = set_id
        core.close_unregistered(streams, registered)

    # -- NodeRegistry --------------------------------------------------------------------------------------------

    async def registered_set(self, node_id: str) -> UUID | None:
        try:
            return self._pods.lookup(node_id)
        except Overflow:
            raise SourceError("source_unhealthy") from None

    # -- StatusSink ----------------------------------------------------------------------------------------------

    async def accepted(self, session: Session) -> bool:
        if not self._open():
            raise SourceError("not_leader" if not self.serving() else "source_unhealthy")
        try:
            if self._pods.lookup(session.node_id) != session.set_id:
                return False
        except Overflow:
            raise SourceError("source_unhealthy") from None
        if session.node_id in self._nodes and self._nodes[session.node_id].session is not session:
            self._metrics.node_superseded.inc()
            log("node_superseded", level="warn", name=session.node_id, set_id=session.set_id)
        hello = session.hello
        state = NodeState(session.set_id, session, frozenset(hello.capabilities))
        epoch, generation, sha = revision_of(hello.active_revision, session.set_id)
        if epoch is not None and generation is not None and sha is not None and hello.active_revision.source_id == f"{SOURCE_PREFIX}:{session.set_id}":
            state.active = Revision(epoch, generation, sha.hex())
            self._ledger.observe(session.set_id, state.active, "hello")
        self._nodes[session.node_id] = state
        self._metrics.streams_open.set(len(self.sessions.by_node))
        self._on_change(session.set_id)
        return True

    async def sent(self, session: Session, snapshot: SetSnapshot) -> None:
        return None

    async def compatibility(self, session: Session, missing: list[str]) -> None:
        state = self._state_of(session)
        if state is not None:
            state.missing = tuple(missing)
            self._on_change(session.set_id)

    async def held(self, session: Session, reason: str | None) -> None:
        state = self._state_of(session)
        if state is not None:
            state.held = reason
            self._on_change(session.set_id)

    async def result(self, session: Session, snapshot: SetSnapshot, result: pb.ApplyResult) -> None:
        if not self._open():
            raise SourceError("not_leader" if not self.serving() else "source_unhealthy")
        state = self._state_of(session)
        if state is None:
            return
        codes = bounded_codes(error.code for error in result.errors)
        ack = result.status == pb.APPLY_STATUS_ACK
        first = codes[0] if codes else "none"
        self._metrics.apply_results.inc(status="ack" if ack else "nack", code=first if first in APPLY_CODES else "OTHER")
        if ack:
            state.active = _revision_text(snapshot)
            state.nack = None
        else:
            state.nack = Nack(snapshot.epoch, snapshot.generation, codes)
            reported = self._reported_by(result, session.set_id)
            if reported is not None:
                state.active = reported
            if reported is not None and STALE_CODES & set(codes) and self._is_current(snapshot):
                self._ledger.observe(session.set_id, reported, "nack")
        self._on_change(session.set_id)

    def refused(self, code: str) -> None:
        """The core refused a stream before it opened (`stream_refused`); counted by code (a code outside
        `metrics.STREAM_CODES` is counted as `other`)."""
        self._metrics.streams_refused.inc(code=code)

    async def closed(self, session: Session) -> None:
        state = self._nodes.get(session.node_id)
        if state is not None and state.session is session:
            del self._nodes[session.node_id]
        self._metrics.streams_open.set(len(self.sessions.by_node))
        self._on_change(session.set_id)

    def _state_of(self, session: Session) -> NodeState | None:
        state = self._nodes.get(session.node_id)
        return state if state is not None and state.session is session else None

    def _is_current(self, snapshot: SetSnapshot) -> bool:
        view = self._views.get(snapshot.set_id)
        return view is not None and view.snapshot.key == snapshot.key

    @staticmethod
    def _reported_by(result: pb.ApplyResult, set_id: UUID) -> Revision | None:
        epoch, generation, sha = revision_of(result.active_revision, set_id)
        if epoch is None or generation is None or sha is None or result.active_revision.source_id != f"{SOURCE_PREFIX}:{set_id}":
            return None
        return Revision(epoch, generation, sha.hex())

    # -- SecretProvider ---------------------------------------------------------------------------------------------

    def open_value(self, set_id: UUID, pinned: PinnedSecret) -> bytes:
        """The value of a pin, if it still matches its digest. The value itself is never in an exception."""
        if not isinstance(pinned, HeldPin) or hashlib.sha256(pinned.value).digest() != pinned.pin.sha256:
            raise SecretOpenError(pinned.pin.secret_id, pinned.pin.version)
        return pinned.value

    async def revoked(self, snapshot: SetSnapshot) -> Sequence[PinRef]:
        """K1 revokes nothing by itself: a leaked key is replaced by changing the Secret (design 10.6)."""
        return ()

    # -- reports for status and recovery ------------------------------------------------------------------------------

    def report(self, set_id: UUID) -> SetReport:
        view = self._views.get(set_id)
        current = _revision_text(view.snapshot) if view is not None else None
        states = [state for state in self._nodes.values() if state.set_id == set_id]
        at_current = [state for state in states if current is not None and state.active is not None and state.active == current]
        missing = sorted({name for state in states for name in state.missing})
        nacks = [
            state.nack
            for state in states
            if state.nack is not None and current is not None and (state.nack.epoch, state.nack.generation) == (current.epoch, current.generation)
        ]
        permanent = [nack for nack in nacks if nack.permanent]
        pick = permanent[0] if permanent else (nacks[0] if nacks else None)
        return SetReport(len(states), len(at_current), tuple(missing), pick)

    def highest_reported(self, set_id: UUID) -> Revision | None:
        """The highest revision any connected node of the set runs, for the epoch seed and recovery."""
        best: Revision | None = None
        for state in self._nodes.values():
            if state.set_id == set_id and state.active is not None and (best is None or state.active.ahead_of(best)):
                best = state.active
        return best

    def connected_nodes(self) -> int:
        return len(self._nodes)


def listen_config(settings: Settings) -> ListenConfig:
    """The core's listener from the `distributor` settings. The core also serves its own health endpoint; the
    controller binds it to a loopback port nothing uses, because readiness is the controller's own (design 15)."""
    d = settings.distributor
    assert d is not None, "distributor settings are required to serve"
    return ListenConfig(d.host, d.port, "127.0.0.1", 0, d.certificate_file, d.private_key_file, d.client_ca_file)


def make_core(settings: Settings, distribution: Distribution) -> DistributorCore:
    return DistributorCore(
        listen_config(settings),
        source=distribution,
        registry=distribution,
        status=distribution,
        gate=distribution,
        secrets=distribution,
        sessions=distribution.sessions,
        immediate_heartbeat=True,
        on_refused=distribution.refused,
    )
