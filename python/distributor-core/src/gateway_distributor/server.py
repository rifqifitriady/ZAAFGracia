"""The stream server of the core (C2 spec §5.2, §7; K1 spec §4.3): gRPC server, stream handling and
lifecycle of the listeners.

`DistributorCore.start` binds the mTLS gRPC server and the health endpoint; `stop` closes every stream
with `UNAVAILABLE shutting_down` and waits for each stream's last status write. What happens around
that (a database, an outbox, rollouts, a Kubernetes watch) belongs to the host, which reaches the core
through the interfaces of `gateway_distributor.interfaces`.

Each accepted stream is one handler coroutine: it waits on the next node message, its control
events (new snapshot, close) and its timers in one loop, so it reads the node only as fast as it
handles messages (gRPC flow control holds the rest) and leaves no task behind when it ends.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import grpc

from gateway_distributor import sessions
from gateway_distributor.errors import SourceError
from gateway_distributor.health import start as start_health
from gateway_distributor.identity import REQUIRED_TLS_VERSION, IdentityInvalid, PeerIdentity, peer_identity
from gateway_distributor.interfaces import AlwaysServing, LaneHost, NodeRegistry, NoLanes, SecretProvider, SnapshotSource, SourceGate, StatusSink
from gateway_distributor.logs import log
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.proto.gateway.control.v1 import control_pb2_grpc as rpc
from gateway_distributor.sessions import Close, Session, SessionRegistry, missing_for
from gateway_distributor.snapshot import SecretOpenError, SetSnapshot

RECEIVE_CAP_BYTES = 256 * 1024
SEND_CAP_BYTES = 8 * 1024 * 1024
SHUTDOWN_GRACE_SECONDS = 1.0

# When a lane has something due that cannot go yet, the stream looks again after this long.
LANE_POLL_SECONDS = 0.25

# gRPC server limits (spec §7.1 constants; decisions OD2 and OD3 of the C2 design). Read at use time, so tests
# can shorten them.
# Keepalive: a PING every 20 s, also while no data flows, and no answer within 10 s closes the
# connection. A paused or half-dead node is then cut even while nothing is written, within the same
# 30 s as the idle timeout. gatewayd sends no PING of its own, and h2 answers the server's, so
# neither side sees too many pings. grpcio 1.85 times the PING with `grpc.http2.ping_timeout_ms`
# (default 60 s): `grpc.keepalive_timeout_ms` alone never cut a peer that stopped answering, so both
# get the 10 s.
KEEPALIVE_TIME_MS = 20_000
KEEPALIVE_TIMEOUT_MS = 10_000
# A TCP connection must complete the TLS handshake within 5 s instead of gRPC's default 120 s: an
# unauthenticated peer holding idle connections needs 24 times the rate to hold as many descriptors.
# A node's connect plus TLS has 10 s in total, but on a working network the
# handshake takes milliseconds.
HANDSHAKE_TIMEOUT_MS = 5_000
# A connection with no RPC for 30 s is closed. A node opens Connect right after its handshake, and an
# open Connect is never idle (heartbeats every 10 s), so this only cuts connections without a use,
# within the same 30 s bound as a silent stream.
MAX_CONNECTION_IDLE_MS = 30_000
# Every connection is renewed after about 1 h (gRPC adds +-10 % jitter, so a fleet that connected at
# once spreads over 12 minutes); the stream on it may run 5 more minutes, more than the 120 s apply
# timeout, then ends and the node reconnects. 1 h is far past the 60 s after which a stream resets
# the node's backoff, so the reconnect waits only 0.5-1 s, and the resent snapshot is a duplicate
# the node ACKs without applying it again.
MAX_CONNECTION_AGE_MS = 3_600_000
MAX_CONNECTION_AGE_GRACE_MS = 300_000
# gRPC's own cap on RPCs at once, those still waiting for Hello included: the stream cap plus room
# for refusals and supersedes in progress (1100).
RPC_HEADROOM = 100


def server_options() -> list[tuple[str, int]]:
    return [
        ("grpc.max_receive_message_length", RECEIVE_CAP_BYTES),
        ("grpc.max_send_message_length", SEND_CAP_BYTES),
        # A second distributor on the same address must fail to bind, not share the port.
        ("grpc.so_reuseport", 0),
        ("grpc.keepalive_time_ms", KEEPALIVE_TIME_MS),
        ("grpc.keepalive_timeout_ms", KEEPALIVE_TIMEOUT_MS),
        ("grpc.http2.ping_timeout_ms", KEEPALIVE_TIMEOUT_MS),
        ("grpc.http2.max_pings_without_data", 0),
        ("grpc.server_handshake_timeout_ms", HANDSHAKE_TIMEOUT_MS),
        ("grpc.max_connection_idle_ms", MAX_CONNECTION_IDLE_MS),
        ("grpc.max_connection_age_ms", MAX_CONNECTION_AGE_MS),
        ("grpc.max_connection_age_grace_ms", MAX_CONNECTION_AGE_GRACE_MS),
    ]


class ListenUnavailable(Exception):
    """The gRPC or the health address could not be bound."""


def grpc_address(host: str, port: int) -> str:
    """A gRPC bind target: an IPv6 literal keeps its brackets (`[::1]:8471`). The settings hold the
    bare host, which is what asyncio wants for the health listener."""
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


@dataclass(frozen=True)
class ListenConfig:
    """Where the core listens: the gRPC address with the server certificate, key and the CA that must
    have issued the node certificates, and the plain-HTTP health address."""

    host: str
    port: int
    health_host: str
    health_port: int
    tls_cert_file: Path
    tls_key_file: Path
    client_ca_file: Path


class DistributorCore:
    """The listeners and the state the stream handlers share. `sessions` may be passed in, so a host
    that must see the open streams before the core exists (the control plane's rollout monitor) shares
    one registry. `immediate_heartbeat` sends the first `Heartbeat` as soon as a stream is accepted
    instead of after `sessions.HEARTBEAT_SECONDS` (meant for the Kubernetes controller, K1 spec §11.1).
    `ready_reasons` is the host's readiness check for the health endpoint (default: only the core's own
    `listen_unavailable`). `on_refused` is called with the code of every stream refused before it opened
    (the code the `stream_refused` log line carries), for a host that counts them; it must not raise."""

    def __init__(
        self,
        listen: ListenConfig,
        *,
        source: SnapshotSource,
        registry: NodeRegistry,
        status: StatusSink,
        gate: SourceGate | None = None,
        secrets: SecretProvider | None = None,
        lanes: LaneHost | None = None,
        sessions: SessionRegistry | None = None,
        immediate_heartbeat: bool = False,
        ready_reasons: Callable[[], Awaitable[list[str]]] | None = None,
        on_refused: Callable[[str], None] | None = None,
    ) -> None:
        self.config = listen
        self.source = source
        self.registry = registry
        self.status = status
        self.gate: SourceGate = gate if gate is not None else AlwaysServing()
        self.secrets = secrets
        self.lanes: LaneHost = lanes if lanes is not None else NoLanes()
        self.sessions = sessions if sessions is not None else SessionRegistry()
        self.immediate_heartbeat = immediate_heartbeat
        self._ready_reasons = ready_reasons
        self.on_refused = on_refused
        self.port: int | None = None
        self.health_port: int | None = None
        self.stopping = False
        # Handlers of accepted streams; `stop` waits for them (their last status write).
        self._streams: set[asyncio.Task[Any]] = set()
        self._server: grpc.aio.Server | None = None
        self._health: asyncio.Server | None = None

    async def start(self) -> None:
        """Binds the gRPC server and the health endpoint. Raises `ListenUnavailable`; the caller then
        calls `stop`, which is safe after a partial start."""
        server = grpc.aio.server(options=server_options(), maximum_concurrent_rpcs=sessions.MAX_STREAMS + RPC_HEADROOM)
        self._server = server
        rpc.add_ConfigurationServiceServicer_to_server(_Servicer(self), server)
        credentials = grpc.ssl_server_credentials(
            [(self.config.tls_key_file.read_bytes(), self.config.tls_cert_file.read_bytes())],
            root_certificates=self.config.client_ca_file.read_bytes(),
            require_client_auth=True,
        )
        try:
            self.port = server.add_secure_port(grpc_address(self.config.host, self.config.port), credentials)
        except RuntimeError:
            raise ListenUnavailable("distributor.listen.address") from None
        await server.start()
        try:
            self._health = await start_health(self.config.health_host, self.config.health_port, self.ready_reasons)
        except OSError:
            raise ListenUnavailable("distributor.health_address") from None
        self.health_port = self._health.sockets[0].getsockname()[1]

    @property
    def open_streams(self) -> frozenset[asyncio.Task[Any]]:
        """The handlers of the accepted streams that have not ended yet, as a copy."""
        return frozenset(self._streams)

    @property
    def listening(self) -> bool:
        return self._server is not None and bool(self.port) and not self.stopping

    async def ready_reasons(self) -> list[str]:
        reasons = list(await self._ready_reasons()) if self._ready_reasons is not None else []
        if not self.listening:
            reasons.append("listen_unavailable")
        return reasons

    async def stop(self) -> None:
        """Closes every stream with `UNAVAILABLE shutting_down`, waits up to the grace period for
        their handlers, then stops the server (cancelling streams still waiting for Hello) and the
        health endpoint. Safe to call more than once."""
        self.stopping = True
        self.sessions.close_all(grpc.StatusCode.UNAVAILABLE, "shutting_down")
        if self._streams:
            await asyncio.wait(list(self._streams), timeout=SHUTDOWN_GRACE_SECONDS)
        if self._server is not None:
            await self._server.stop(SHUTDOWN_GRACE_SECONDS)
        if self._streams:
            await asyncio.wait(list(self._streams), timeout=SHUTDOWN_GRACE_SECONDS)
        if self._health is not None:
            self._health.close()
            await self._health.wait_closed()

    def close_unregistered(self, streams: Iterable[Session], registered: Mapping[str, UUID]) -> None:
        """Closes those of `streams` that are no longer registered to the set they were accepted for:
        `registered` is the registry's answer for their nodes (a node missing from it is not
        registered). The host passes the sessions it captured before it asked its registry, so an answer
        read while an older stream was open never closes a newer stream of the same node. The host calls
        this on a registry change and on its periodic re-check."""
        for session in streams:
            if registered.get(session.node_id) != session.set_id:
                session.close(grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")


async def _refuse(d: DistributorCore, context: grpc.aio.ServicerContext, code: grpc.StatusCode, details: str, peer: PeerIdentity | None) -> None:
    log(
        "stream_refused",
        level="warn",
        code=details,
        node_id=peer.node_id if peer else None,
        serial=peer.serial if peer else None,
        peer=context.peer(),
    )
    if d.on_refused is not None:
        d.on_refused(details)
    await context.abort(code, details)


class _Servicer(rpc.ConfigurationServiceServicer):
    def __init__(self, distributor: DistributorCore) -> None:
        self.d = distributor

    async def Connect(self, request_iterator: AsyncIterator[pb.NodeMessage], context: grpc.aio.ServicerContext) -> None:  # type: ignore[override]  # noqa: N802 (gRPC method name)
        await _connect(self.d, request_iterator, context)


async def _connect(d: DistributorCore, request_iterator: AsyncIterator[pb.NodeMessage], context: grpc.aio.ServicerContext) -> None:
    """The checks of spec §5.2 in order, then the stream. Every refusal and every close ends the RPC
    through `context.abort` (which raises `grpc.aio.AbortError`)."""
    try:
        peer = peer_identity(context.auth_context())
    except IdentityInvalid:
        return await _refuse(d, context, grpc.StatusCode.UNAUTHENTICATED, "identity_invalid", None)
    # The gate comes before the registry: a standby or a source that is not current answers every node
    # the same way, whatever its registry knows (K1 spec §11.3).
    if not d.gate.serving():
        return await _refuse(d, context, grpc.StatusCode.UNAVAILABLE, "not_leader", peer)
    if not d.gate.healthy():
        return await _refuse(d, context, grpc.StatusCode.UNAVAILABLE, "source_unhealthy", peer)
    try:
        set_id = await d.registry.registered_set(peer.node_id)
    except SourceError as error:  # e.g. database_unavailable or database_timeout; the node backs off
        return await _refuse(d, context, grpc.StatusCode.UNAVAILABLE, error.code, peer)
    if set_id is None:
        return await _refuse(d, context, grpc.StatusCode.PERMISSION_DENIED, "node_not_registered", peer)
    messages = aiter(request_iterator)
    try:
        first = await asyncio.wait_for(_next(messages), sessions.HELLO_TIMEOUT_SECONDS)
    except TimeoutError:
        return await _refuse(d, context, grpc.StatusCode.INVALID_ARGUMENT, "hello_timeout", peer)
    except StopAsyncIteration:
        return await _refuse(d, context, grpc.StatusCode.INVALID_ARGUMENT, "hello_required", peer)
    if not first.HasField("hello"):
        return await _refuse(d, context, grpc.StatusCode.INVALID_ARGUMENT, "hello_required", peer)
    if first.hello.node_id != peer.node_id:
        return await _refuse(d, context, grpc.StatusCode.PERMISSION_DENIED, "node_id_mismatch", peer)
    if d.stopping:
        return await _refuse(d, context, grpc.StatusCode.UNAVAILABLE, "shutting_down", peer)
    if _live_others(d, peer.node_id) >= sessions.MAX_STREAMS:
        return await _refuse(d, context, grpc.StatusCode.RESOURCE_EXHAUSTED, "too_many_streams", peer)
    # No await between the checks above and `add`: the stream count and the registry stay consistent.
    handler = asyncio.current_task()
    session = Session(peer.node_id, set_id, peer, first.hello, context.peer(), task=handler)
    d.lanes.open(session)
    older = d.sessions.add(session)
    if older is not None:
        older.supersede()
    if handler is not None:
        d._streams.add(handler)
    code = "node_closed"
    opened = False  # a stream refused at the accept write logs `stream_refused` only, never `stream_closed`
    try:
        try:
            registered = await d.status.accepted(session)
        except SourceError as error:  # e.g. database_unavailable or database_timeout; the node backs off
            return await _refuse(d, context, grpc.StatusCode.UNAVAILABLE, error.code, peer)
        if not registered:
            return await _refuse(d, context, grpc.StatusCode.PERMISSION_DENIED, "node_not_registered", peer)
        opened = True
        log("stream_opened", node_id=peer.node_id, set_id=set_id, serial=peer.serial, peer=context.peer())
        await context.send_initial_metadata(())
        await _run(d, session, messages, context)
    except Close as close:
        code = close.details
        session.closing = close
        await _end(context, close)
    except asyncio.CancelledError:
        superseded = session.closing
        if superseded is None or handler is None or handler.cancelling() > 1:
            code = "cancelled"  # the node cancelled the RPC, or the server stopped
            raise
        handler.uncancel()  # cancelled by `Session.supersede` alone: end with its status
        code = superseded.details
        await _end(context, superseded)
    except grpc.aio.AbortError:
        raise
    except SourceError as error:
        code = error.code
        session.closing = Close(grpc.StatusCode.UNAVAILABLE, error.code)
        await _end(context, session.closing)
    except Exception as error:
        # Never the message: it can carry node-supplied text. gRPC ends the RPC with UNKNOWN.
        code = "internal_error"
        log("stream_failed", level="error", node_id=peer.node_id, reason=type(error).__name__)
        raise
    finally:
        d.sessions.remove(session)
        d.lanes.close(session)
        try:
            await d.status.closed(session)
        except Exception as error:  # noqa: BLE001 - startup marks every node disconnected again
            log("status_write_failed", level="error", node_id=session.node_id, reason=type(error).__name__)
        if opened:
            log("stream_closed", node_id=peer.node_id, code=code)
        if handler is not None:
            d._streams.discard(handler)


def _live_others(d: DistributorCore, node_id: str) -> int:
    """Live stream handlers (decision OD2 of the C2 design), without the node's current stream, which a new
    stream supersedes. A superseded handler that has not ended yet still counts."""
    older = d.sessions.by_node.get(node_id)
    return len(d._streams) - (1 if older is not None and older.task in d._streams else 0)


async def _end(context: grpc.aio.ServicerContext, close: Close) -> None:
    """Ends the RPC with `close`'s status (`context.abort` raises `grpc.aio.AbortError`). When the
    peer stopped reading, the status waits behind the unsent data: after `CLOSE_TIMEOUT_SECONDS` the
    handler ends as cancelled, and gRPC cancels the call, which drops that data."""
    try:
        await asyncio.wait_for(context.abort(close.code, close.details), sessions.CLOSE_TIMEOUT_SECONDS)
    except TimeoutError:
        raise asyncio.CancelledError from None


async def _write(context: grpc.aio.ServicerContext, message: pb.ControlMessage) -> None:
    """`context.write` with the write deadline (decision OD2 of the C2 design). Without it, a node that stops
    reading holds its handler, and the snapshot it was sent, for as long as the connection lives."""
    try:
        await asyncio.wait_for(context.write(message), sessions.WRITE_TIMEOUT_SECONDS)
    except TimeoutError:
        raise Close(grpc.StatusCode.UNAVAILABLE, "write_timeout") from None


async def _next(messages: AsyncIterator[pb.NodeMessage]) -> pb.NodeMessage:
    return await anext(messages)


def _check_gate(d: DistributorCore) -> None:
    """Raises `Close` when the host's gate is closed: a standby or an unhealthy source writes nothing, whether
    the message is a heartbeat, a snapshot just offered, the one that waited for an answer, or a retry."""
    if not d.gate.serving():
        raise Close(grpc.StatusCode.UNAVAILABLE, "not_leader")
    if not d.gate.healthy():
        raise Close(grpc.StatusCode.UNAVAILABLE, "source_unhealthy")


async def _gated_write(d: DistributorCore, context: grpc.aio.ServicerContext, message: pb.ControlMessage) -> None:
    """`_write` for a credential lane: a closed gate stops a lane's message like any other write."""
    _check_gate(d)
    await _write(context, message)


async def _offer(d: DistributorCore, session: Session, snapshot: SetSnapshot, context: grpc.aio.ServicerContext) -> float | None:
    """Sends `snapshot` now (returns its apply deadline), keeps it as the waiting one, or drops it
    for an incompatible node. A snapshot not newer than one this stream already had is ignored."""
    _check_gate(d)
    session.desired = snapshot  # every offer is the node's desired snapshot
    if not session.is_new(snapshot):
        # The desired revision went back (a halted rollout): the stream's loop tells the lanes later in this turn.
        await _release(d, session, snapshot)
        return None
    session.newest = (snapshot.epoch, snapshot.generation)
    session.deferred = None  # a newer snapshot replaces one that waits for a lane
    session.reset_retry()  # a newer revision replaces a pending retry (D3)
    missing = missing_for(snapshot, session.hello)
    if missing != session.missing:  # only a change is written, never one write per offer
        await d.status.compatibility(session, missing)
        session.missing = missing
    if missing:
        session.waiting = None  # the newest generation supersedes an older waiting one
        return None
    session.lane_newest = snapshot
    await _declare(d, session)
    if session.in_flight is not None:
        session.waiting = snapshot
        return None
    return await _send(d, session, snapshot, context)


async def _declare(d: DistributorCore, session: Session) -> None:
    """Tells the host's lanes what they serve when it changed: the stream's newest compatible snapshot and the node's
    desired one, if compatible. A key set is sent to a node only while its desired or its newest revision declares it."""
    snapshots: list[SetSnapshot] = []
    for snapshot in (session.lane_newest, session.desired):
        if snapshot is None or any(snapshot.key == other.key for other in snapshots):
            continue
        if snapshot is session.lane_newest or not missing_for(snapshot, session.hello):
            snapshots.append(snapshot)
    keys = tuple(snapshot.key for snapshot in snapshots)
    if keys != session.lanes_for:
        session.lanes_for = keys
        await d.lanes.declare(session, snapshots)


async def _hold(d: DistributorCore, session: Session, snapshot: SetSnapshot, reason: str) -> None:
    await d.status.held(session, reason)
    session.held = snapshot.key


async def _release(d: DistributorCore, session: Session, snapshot: SetSnapshot) -> None:
    """The offer is not newer than what this stream had, so nothing is sent. A hold written for another
    revision is out of date when the node's desired one changed (a halted rollout puts it back on its
    baseline, which it already runs): it is cleared unless that revision is held too."""
    if session.held is None or session.held == snapshot.key:
        return
    if session.deferred is not None and session.deferred.key != snapshot.key:
        session.deferred = None  # the node's desired revision changed: the one that waited for a lane is not sent
    if await _held(d, session, snapshot, lanes=False):
        return
    await d.status.held(session, None)
    session.held = None


async def _held(d: DistributorCore, session: Session, snapshot: SetSnapshot, *, lanes: bool = True) -> bool:
    """True when `snapshot` is not to be sent for a reason about secrets: it pins a revoked version, it
    carries secrets on a stream that is not TLS 1.3, or it needs the bundle and this distributor has no
    provider. The node keeps what it runs and
    `node_status.held_reason` says why. A newer revision (or a rollback) that does not have the problem
    replaces the hold: it is an ordinary offer.

    A host's lanes (`LaneHost.hold_reason`) can hold a snapshot too, for what it needs but the node does not have
    yet (the control plane: key sets); the snapshot then waits in `session.deferred` until `releasable`. `lanes` is
    False when the snapshot is not going to be sent (`_release`), so a lane never defers a revision that was not offered."""
    reason = await d.lanes.hold_reason(session, snapshot) if lanes else None
    if not session.is_desired(snapshot):
        return True  # a retract or a newer offer landed while the lane decided: no hold is recorded for a revision that is not sent
    if reason is not None:
        session.deferred = snapshot
        await _hold(d, session, snapshot, reason)
        log("snapshot_held", level="info", node_id=session.node_id, set_id=session.set_id, snapshot_id=snapshot.snapshot_id, reason=reason)
        return True
    if session.deferred is not None and session.deferred.key == snapshot.key:
        session.deferred = None
    if d.secrets is None:
        if "secret_bundle" not in snapshot.required:
            return False
        await _hold(d, session, snapshot, "secret_provider_missing")
        log(
            "snapshot_held",
            level="error",
            node_id=session.node_id,
            set_id=session.set_id,
            snapshot_id=snapshot.snapshot_id,
            reason="secret_provider_missing",
        )
        return True
    if not snapshot.pins:
        return False
    if session.peer.tls_version != REQUIRED_TLS_VERSION:  # also when the version is unknown: fail closed
        await _hold(d, session, snapshot, "tls_version")
        log(
            "snapshot_held",
            level="warn",
            node_id=session.node_id,
            set_id=session.set_id,
            snapshot_id=snapshot.snapshot_id,
            reason="tls_version",
        )
        return True
    revoked = await d.secrets.revoked(snapshot)
    if not session.is_desired(snapshot):
        return True  # as above, for the await on the secret store
    if not revoked:
        return False
    await _hold(d, session, snapshot, "secret_revoked")
    for pin in revoked[:20]:
        log(
            "snapshot_held",
            level="warn",
            node_id=session.node_id,
            set_id=session.set_id,
            snapshot_id=snapshot.snapshot_id,
            reason="secret_revoked",
            secret_id=pin.secret_id,
            secret_version=pin.version,
        )
    return True


async def _send(d: DistributorCore, session: Session, snapshot: SetSnapshot, context: grpc.aio.ServicerContext) -> float | None:
    """Writes `snapshot` and returns its apply deadline; None when it was held back or cannot be built."""
    _check_gate(d)
    if await _held(d, session, snapshot):
        return None
    if not session.is_desired(snapshot):
        # The awaits above (a lane's hold, the status sink) and the waits behind an unanswered snapshot or a retry timer
        # let a retract or a newer offer move the node's desired snapshot: this one is not sent, whichever path
        # brought it here. The check comes before the message is built, so no secret is opened for a revision that is
        # not sent; building it does not yield to the loop, so nothing between this check and the write does.
        return None
    failed: tuple[str, int] | None = None
    try:
        message = snapshot.message(d.secrets.open_value if d.secrets is not None else None)
    except SecretOpenError as error:
        failed = (error.secret_id, error.version)
    if failed is not None:
        # Outside the handler: while it runs, the traceback keeps the frame that built the message, and
        # with it the values of the pins opened before the one that failed, for the whole database round trip.
        await _hold(d, session, snapshot, "secret_unavailable")
        log(
            "secret_open_failed",
            level="error",
            node_id=session.node_id,
            set_id=session.set_id,
            snapshot_id=snapshot.snapshot_id,
            secret_id=failed[0],
            secret_version=failed[1],
        )
        return None
    await _write(context, message)
    session.in_flight = snapshot
    session.held = None
    await d.status.sent(session, snapshot)
    log("snapshot_sent", node_id=session.node_id, set_id=session.set_id, snapshot_id=snapshot.snapshot_id)
    return asyncio.get_running_loop().time() + sessions.APPLY_TIMEOUT_SECONDS


async def _result(d: DistributorCore, session: Session, result: pb.ApplyResult, context: grpc.aio.ServicerContext) -> tuple[bool, float | None]:
    """(matched, apply deadline). Not matched: another snapshot id, ignored. Matched: the deadline
    of the waiting snapshot when it was sent now, else None."""
    in_flight = session.in_flight
    if in_flight is None or result.attempted_snapshot_id != in_flight.snapshot_id:
        log("apply_result_unexpected", level="warn", node_id=session.node_id, snapshot_id=result.attempted_snapshot_id[:128])
        return (False, None)
    await d.status.result(session, in_flight, result)
    ack = result.status == pb.APPLY_STATUS_ACK
    log(
        "apply_result",
        level="info" if ack else "warn",
        node_id=session.node_id,
        snapshot_id=in_flight.snapshot_id,
        status="ack" if ack else "nack",
        error_codes=sorted({e.code[:64] for e in result.errors})[:20],
    )
    session.in_flight = None
    waiting, session.waiting = session.waiting, None
    if waiting is not None:
        return (True, await _send(d, session, waiting, context))
    # D3: the stream's loop sends it again when `retry_at` comes; nothing here waits.
    if ack:
        session.reset_retry()
    elif sessions.is_temporary(result):
        session.schedule_retry(in_flight, asyncio.get_running_loop().time())
    else:
        session.retry = None  # permanent: never sent again on this stream
    return (True, None)


async def _cancel(*tasks: asyncio.Future[Any] | None) -> None:
    """Cancels the pending ones and collects every outcome, so a read that ended (the node closed its
    side) while the handler was busy elsewhere never logs "Task exception was never retrieved"."""
    present = [task for task in tasks if task is not None]
    for task in present:
        task.cancel()
    await asyncio.gather(*present, return_exceptions=True)


async def _run(d: DistributorCore, session: Session, messages: AsyncIterator[pb.NodeMessage], context: grpc.aio.ServicerContext) -> None:
    """Returns when the node ends the stream; raises Close for every other end. The timers are
    checked on every turn, so a node that keeps sending cannot hold them off."""
    loop = asyncio.get_running_loop()
    reading: asyncio.Task[pb.NodeMessage] | None = None
    waiting: asyncio.Task[tuple[str, Any]] | None = None
    try:
        apply_deadline: float | None = None
        # The node's own desired snapshot from the set's view (C3 §9); none offers nothing.
        current = await d.source.current(session.set_id)
        snapshot = current.desired(session.node_id) if current is not None else None
        if snapshot is not None:
            apply_deadline = await _offer(d, session, snapshot, context)
        now = loop.time()
        # The first heartbeat is due at once when the host asked for it, else after one interval.
        next_beat = now if d.immediate_heartbeat else now + sessions.HEARTBEAT_SECONDS
        idle_deadline, sequence = now + sessions.IDLE_TIMEOUT_SECONDS, 0
        expiry = now + session.seconds_to_expiry()
        while True:
            now = loop.time()
            if now >= expiry:
                raise Close(grpc.StatusCode.UNAUTHENTICATED, "certificate_expired")
            if apply_deadline is not None and now >= apply_deadline:
                raise Close(grpc.StatusCode.DEADLINE_EXCEEDED, "apply_timeout")
            if (lane_reason := d.lanes.expired(session, now)) is not None:
                raise Close(grpc.StatusCode.DEADLINE_EXCEEDED, lane_reason)
            if now >= idle_deadline:
                raise Close(grpc.StatusCode.UNAVAILABLE, "heartbeat_timeout")
            if now >= next_beat:
                _check_gate(d)  # also read before every offer and every send, so a closed gate stops them at once
                sequence += 1
                await _write(context, pb.ControlMessage(heartbeat=pb.Heartbeat(sequence=sequence)))
                next_beat = now + sessions.HEARTBEAT_SECONDS
            await d.lanes.pump(session, lambda message: _gated_write(d, context, message), now, after_snapshot=False)
            if session.retry is not None and session.in_flight is None and now >= session.retry_at:
                retry, session.retry = session.retry, None
                apply_deadline = await _send(d, session, retry, context)
            if waiting is None:
                waiting = asyncio.create_task(session.events.get())
            if reading is None:
                reading = asyncio.create_task(_next(messages))
            retry_at = session.retry_at if session.retry is not None and session.in_flight is None else float("inf")
            lane_at = d.lanes.wake_at(session, loop.time())
            deadline = min(
                next_beat, idle_deadline, expiry, retry_at, apply_deadline if apply_deadline is not None else float("inf"),
                max(lane_at, loop.time() + LANE_POLL_SECONDS) if lane_at is not None else float("inf"),
            )
            await asyncio.wait({waiting, reading}, timeout=max(0.0, deadline - loop.time()), return_when=asyncio.FIRST_COMPLETED)
            # Control events first: a close or a snapshot is never starved by a chatty node.
            if waiting.done():
                kind, value = waiting.result()
                waiting = None
                if kind == "close":
                    raise value
                if kind == "lane":
                    session.lane_poked = False
                offered = session.take_offer()
                if offered is not None:
                    sent = await _offer(d, session, offered, context)
                    apply_deadline = sent if sent is not None else apply_deadline
            if reading.done():
                done, reading = reading, None
                try:
                    message = done.result()
                except StopAsyncIteration:
                    return  # the node closed its side
                # Any message from the node resets the idle timer.
                idle_deadline = loop.time() + sessions.IDLE_TIMEOUT_SECONDS
                session.seen = True
                if message.HasField("hello"):
                    raise Close(grpc.StatusCode.INVALID_ARGUMENT, "unexpected_hello")
                if message.HasField("apply_result"):
                    matched, sent = await _result(d, session, message.apply_result, context)
                    if matched:
                        apply_deadline = sent
                elif (lane_close := await d.lanes.on_message(session, message, loop.time())) is not None:
                    raise Close(grpc.StatusCode.UNAVAILABLE, lane_close)
            # Every turn, after the offers: a desired revision that went back (an offer that is not newer), or one a retract
            # changed outside the loop, is what the lanes serve from now on, beside the newest.
            await _declare(d, session)
            deferred = session.deferred
            if deferred is not None and session.in_flight is None and d.lanes.releasable(session, deferred):
                session.deferred = None
                sent = await _send(d, session, deferred, context)
                apply_deadline = sent if sent is not None else apply_deadline
            await d.lanes.pump(session, lambda message: _gated_write(d, context, message), loop.time(), after_snapshot=True)
    finally:
        await _cancel(waiting, reading)
