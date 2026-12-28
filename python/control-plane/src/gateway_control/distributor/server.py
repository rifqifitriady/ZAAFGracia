"""The distributor process (C2 spec §5.2, §7): gRPC server, stream handling and lifecycle.

Startup: open the pool (min 2, max 5); mark every node disconnected and restart every soak; drain the
outbox backlog; start the rollout monitor; LISTEN; bind gRPC with a required client certificate; serve health. Shutdown closes every stream
with `UNAVAILABLE shutting_down` and waits for each stream's last status write.

Each accepted stream is one handler coroutine: it waits on the next node message, its control
events (new snapshot, close) and its timers in one loop, so it reads the node only as fast as it
handles messages (gRPC flow control holds the rest) and leaves no task behind when it ends.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import Any
from uuid import UUID

import grpc

from gateway_control import plan
from gateway_control.distributor import sessions
from gateway_control.distributor import status as status_writes
from gateway_control.distributor.health import start as start_health
from gateway_control.distributor.identity import REQUIRED_TLS_VERSION, IdentityInvalid, PeerIdentity, peer_identity
from gateway_control.distributor.outbox_consumer import OutboxConsumer
from gateway_control.distributor.plan_cache import SecretOpenError, SetPlan, SetSnapshot
from gateway_control.distributor.rollout_monitor import RolloutMonitor, utc_now
from gateway_control.distributor.secret_provider import ManagedSecrets, SecretProvider
from gateway_control.distributor.sessions import Close, Session, SessionRegistry, missing_for
from gateway_control.distributor.status import StatusWriter
from gateway_control.logs import log
from gateway_control.problems import Problem
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.proto.gateway.control.v1 import control_pb2_grpc as rpc
from gateway_control.secret_keys import FileKeyWrap
from gateway_control.settings import Settings, load_keks
from gateway_control.store import node_identities as identities_store
from gateway_control.store import node_status as status_store
from gateway_control.store import rollouts as rollouts_store
from gateway_control.store.pool import Database

POOL_MIN = 2
POOL_MAX = 5
RECEIVE_CAP_BYTES = 256 * 1024
SEND_CAP_BYTES = 8 * 1024 * 1024
REGISTRY_RECHECK_SECONDS = 60.0
SHUTDOWN_GRACE_SECONDS = 1.0
# Startup waits this long for the LISTEN connection before binding (spec §7.1 order); if it is not
# up by then the bind goes ahead, and the consumer's poll after it connects covers the gap.
LISTEN_WAIT_SECONDS = 10.0

# gRPC server limits (spec §7.1 constants; owner decisions OD2 and OD3). Read at use time, so tests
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
# unauthenticated peer holding idle connections needs 24 times the rate to hold as many descriptors
# (security review M2). A node's connect plus TLS has 10 s in total, but on a working network the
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


class Distributor:
    """`listen=False` is the consumer's test hook: no LISTEN connection, only the 5 s poll. `clock`
    is the rollout monitor's (tests drive the soak with it)."""

    def __init__(self, settings: Settings, *, listen: bool = True, clock: Callable[[], datetime] = utc_now) -> None:
        assert settings.distributor is not None
        self.settings = settings
        self.config = settings.distributor
        self.db = Database(settings.dsn, min_size=POOL_MIN, max_size=POOL_MAX)
        self.sessions = SessionRegistry()
        self.status = StatusWriter(self.db)
        self.secrets: SecretProvider | None = (
            ManagedSecrets(FileKeyWrap(load_keks(settings.secrets), settings.secrets.active)) if settings.secrets is not None else None
        )
        self.consumer = OutboxConsumer(
            self.db,
            settings.dsn,
            self.sessions.offer,
            retract=self._retract,
            on_registry=self._registry_changed,
            listen=listen,
            secrets=self.secrets,
        )
        self.monitor = RolloutMonitor(self.db, self.sessions, self.consumer.cache, self.consumer.wake, clock=clock)
        self.port: int | None = None
        self.health_port: int | None = None
        self.stopping = False
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._rechecks: set[asyncio.Task[None]] = set()
        # Handlers of accepted streams; `stop` waits for them (their last status write).
        self._streams: set[asyncio.Task[Any]] = set()
        self._server: grpc.aio.Server | None = None
        self._health: asyncio.Server | None = None

    async def start(self) -> None:
        """Raises DatabaseUnavailable, Problem (a database error after connecting) or
        ListenUnavailable; on any failure everything started so far is stopped again."""
        await self.db.open()
        try:
            async with self.db.connection() as conn, conn.transaction():
                await status_store.disconnect_all(conn)
                # Every node is disconnected now, so every soak restarts (C3 §4.4).
                await rollouts_store.reset_gates(conn)
            await self.consumer.run_pass()
            self._tasks = [
                asyncio.create_task(self.consumer.run(self._stop)),
                asyncio.create_task(self.monitor.run(self._stop)),
                asyncio.create_task(self._maintenance()),
            ]
            if self.consumer.listen:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + LISTEN_WAIT_SECONDS
                while not self.consumer.listening and loop.time() < deadline:
                    await asyncio.sleep(0.01)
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
        except BaseException:
            await self.stop()
            raise
        log("distributor_listening", port=self.port)

    async def ready_reasons(self) -> list[str]:
        reasons = []
        if not await self.db.ping():
            reasons.append("database_unavailable")
        if self._server is None or not self.port or self.stopping:
            reasons.append("listen_unavailable")
        return reasons

    async def stop(self) -> None:
        """Closes every stream with `UNAVAILABLE shutting_down`, waits up to the grace period for
        their handlers, then stops the server (cancelling streams still waiting for Hello), the
        background tasks, the health endpoint and the pool. Safe to call more than once."""
        self.stopping = True
        self._stop.set()
        self.sessions.close_all(grpc.StatusCode.UNAVAILABLE, "shutting_down")
        if self._streams:
            await asyncio.wait(list(self._streams), timeout=SHUTDOWN_GRACE_SECONDS)
        if self._server is not None:
            await self._server.stop(SHUTDOWN_GRACE_SECONDS)
        if self._streams:
            await asyncio.wait(list(self._streams), timeout=SHUTDOWN_GRACE_SECONDS)
        tasks = [*self._tasks, *self._rechecks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._health is not None:
            self._health.close()
            await self._health.wait_closed()
        await self.db.close()

    def _retract(self, set_id: UUID, current: SetPlan | None) -> None:
        """An outbox pass replaced or dropped the set's plan: cancel stale retries, then evaluate the
        set's rollout (a new rollout, a fence, a restore, a state change)."""
        try:
            self.sessions.retract(set_id, current)
        finally:
            self.monitor.poke(set_id)

    def poke_if_cohort(self, session: Session) -> None:
        """A cohort node's accept, close or ApplyResult while its set's rollout is evaluated."""
        cached = self.consumer.cache.get(session.set_id)
        if cached is not None and cached.state in plan.EVALUATED_STATES and session.node_id in cached.cohort:
            self.monitor.poke(session.set_id)

    async def registered_set(self, node_id: str) -> UUID | None:
        async with self.db.connection() as conn, conn.transaction():
            return (await identities_store.sets_of(conn, [node_id])).get(node_id)

    async def recheck(self, node_ids: list[str]) -> None:
        """Closes the streams of nodes that are no longer registered to the set they were accepted for."""
        open_sessions = [self.sessions.by_node[n] for n in node_ids if n in self.sessions.by_node]
        if not open_sessions:
            return
        async with self.db.connection() as conn, conn.transaction():
            registered = await identities_store.sets_of(conn, [s.node_id for s in open_sessions])
        for session in open_sessions:
            if registered.get(session.node_id) != session.set_id:
                session.close(grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")

    async def _safe_recheck(self, node_ids: list[str]) -> None:
        try:
            await self.recheck(node_ids)
        except Exception as error:  # noqa: BLE001 - the periodic re-check covers these nodes again
            log("registry_recheck_failed", level="error", reason=type(error).__name__)

    def _registry_changed(self, node_id: str) -> None:
        if self.stopping:
            return
        task = asyncio.create_task(self._safe_recheck([node_id]))
        self._rechecks.add(task)
        task.add_done_callback(self._rechecks.discard)

    async def _maintenance(self) -> None:
        """`last_seen_at` every `status.SEEN_FLUSH_SECONDS`; every open stream's registration every
        `REGISTRY_RECHECK_SECONDS`. Both are read at use time."""
        loop = asyncio.get_running_loop()
        next_flush = loop.time() + status_writes.SEEN_FLUSH_SECONDS
        next_recheck = loop.time() + REGISTRY_RECHECK_SECONDS
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), max(0.0, min(next_flush, next_recheck) - loop.time()))
            if self._stop.is_set():
                return
            now = loop.time()
            if now >= next_flush:
                next_flush = now + status_writes.SEEN_FLUSH_SECONDS
                try:
                    await self.status.flush_seen(list(self.sessions.by_node.values()))
                except Exception as error:  # noqa: BLE001 - the next flush writes it again
                    log("status_flush_failed", level="error", reason=type(error).__name__)
            if now >= next_recheck:
                next_recheck = now + REGISTRY_RECHECK_SECONDS
                await self._safe_recheck(list(self.sessions.by_node))


async def _refuse(context: grpc.aio.ServicerContext, code: grpc.StatusCode, details: str, peer: PeerIdentity | None) -> None:
    log(
        "stream_refused",
        level="warn",
        code=details,
        node_id=peer.node_id if peer else None,
        serial=peer.serial if peer else None,
        peer=context.peer(),
    )
    await context.abort(code, details)


class _Servicer(rpc.ConfigurationServiceServicer):
    def __init__(self, distributor: Distributor) -> None:
        self.d = distributor

    async def Connect(self, request_iterator: AsyncIterator[pb.NodeMessage], context: grpc.aio.ServicerContext) -> None:  # type: ignore[override]  # noqa: N802 (gRPC method name)
        await _connect(self.d, request_iterator, context)


async def _connect(d: Distributor, request_iterator: AsyncIterator[pb.NodeMessage], context: grpc.aio.ServicerContext) -> None:
    """The checks of spec §5.2 in order, then the stream. Every refusal and every close ends the RPC
    through `context.abort` (which raises `grpc.aio.AbortError`)."""
    try:
        peer = peer_identity(context.auth_context())
    except IdentityInvalid:
        return await _refuse(context, grpc.StatusCode.UNAUTHENTICATED, "identity_invalid", None)
    try:
        set_id = await d.registered_set(peer.node_id)
    except Problem as problem:  # database_unavailable or database_timeout; the node backs off
        return await _refuse(context, grpc.StatusCode.UNAVAILABLE, problem.code, peer)
    if set_id is None:
        return await _refuse(context, grpc.StatusCode.PERMISSION_DENIED, "node_not_registered", peer)
    messages = aiter(request_iterator)
    try:
        first = await asyncio.wait_for(_next(messages), sessions.HELLO_TIMEOUT_SECONDS)
    except TimeoutError:
        return await _refuse(context, grpc.StatusCode.INVALID_ARGUMENT, "hello_timeout", peer)
    except StopAsyncIteration:
        return await _refuse(context, grpc.StatusCode.INVALID_ARGUMENT, "hello_required", peer)
    if not first.HasField("hello"):
        return await _refuse(context, grpc.StatusCode.INVALID_ARGUMENT, "hello_required", peer)
    if first.hello.node_id != peer.node_id:
        return await _refuse(context, grpc.StatusCode.PERMISSION_DENIED, "node_id_mismatch", peer)
    if d.stopping:
        return await _refuse(context, grpc.StatusCode.UNAVAILABLE, "shutting_down", peer)
    if _live_others(d, peer.node_id) >= sessions.MAX_STREAMS:
        return await _refuse(context, grpc.StatusCode.RESOURCE_EXHAUSTED, "too_many_streams", peer)
    # No await between the checks above and `add`: the stream count and the registry stay consistent.
    handler = asyncio.current_task()
    session = Session(peer.node_id, set_id, peer, first.hello, context.peer(), task=handler)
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
        except Problem as problem:  # database_unavailable or database_timeout; the node backs off
            return await _refuse(context, grpc.StatusCode.UNAVAILABLE, problem.code, peer)
        if not registered:
            return await _refuse(context, grpc.StatusCode.PERMISSION_DENIED, "node_not_registered", peer)
        opened = True
        d.poke_if_cohort(session)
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
    except Problem as problem:
        code = problem.code
        session.closing = Close(grpc.StatusCode.UNAVAILABLE, problem.code)
        await _end(context, session.closing)
    except Exception as error:
        # Never the message: it can carry node-supplied text. gRPC ends the RPC with UNKNOWN.
        code = "internal_error"
        log("stream_failed", level="error", node_id=peer.node_id, reason=type(error).__name__)
        raise
    finally:
        d.sessions.remove(session)
        try:
            await d.status.closed(session)
        except Exception as error:  # noqa: BLE001 - startup marks every node disconnected again
            log("status_write_failed", level="error", node_id=session.node_id, reason=type(error).__name__)
        if opened:
            d.poke_if_cohort(session)
            log("stream_closed", node_id=peer.node_id, code=code)
        if handler is not None:
            d._streams.discard(handler)


def _live_others(d: Distributor, node_id: str) -> int:
    """Live stream handlers (owner decision OD2), without the node's current stream, which a new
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
    """`context.write` with the write deadline (owner decision OD2). Without it, a node that stops
    reading holds its handler, and the snapshot it was sent, for as long as the connection lives."""
    try:
        await asyncio.wait_for(context.write(message), sessions.WRITE_TIMEOUT_SECONDS)
    except TimeoutError:
        raise Close(grpc.StatusCode.UNAVAILABLE, "write_timeout") from None


async def _next(messages: AsyncIterator[pb.NodeMessage]) -> pb.NodeMessage:
    return await anext(messages)


async def _offer(d: Distributor, session: Session, snapshot: SetSnapshot, context: grpc.aio.ServicerContext) -> float | None:
    """Sends `snapshot` now (returns its apply deadline), keeps it as the waiting one, or drops it
    for an incompatible node. A snapshot not newer than one this stream already had is ignored."""
    if not session.is_new(snapshot):
        await _release(d, session, snapshot)
        return None
    session.newest = (snapshot.epoch, snapshot.generation)
    session.reset_retry()  # a newer revision replaces a pending retry (D3)
    missing = missing_for(snapshot, session.hello)
    if missing != session.missing:  # only a change is written, never one write per offer
        await d.status.compatibility(session, missing)
        session.missing = missing
    if missing:
        session.waiting = None  # the newest generation supersedes an older waiting one
        return None
    if session.in_flight is not None:
        session.waiting = snapshot
        return None
    return await _send(d, session, snapshot, context)


async def _hold(d: Distributor, session: Session, snapshot: SetSnapshot, reason: str) -> None:
    await d.status.held(session, reason)
    session.held = snapshot.key


async def _release(d: Distributor, session: Session, snapshot: SetSnapshot) -> None:
    """The offer is not newer than what this stream had, so nothing is sent. A hold written for another
    revision is out of date when the node's desired one changed (a halted rollout puts it back on its
    baseline, which it already runs): it is cleared unless that revision is held too."""
    if session.held is None or session.held == snapshot.key:
        return
    if await _held(d, session, snapshot):
        return
    await d.status.held(session, None)
    session.held = None


async def _held(d: Distributor, session: Session, snapshot: SetSnapshot) -> bool:
    """True when `snapshot` is not to be sent for a reason about secrets: it pins a revoked version, it
    carries secrets on a stream that is not TLS 1.3, or it needs the bundle and this distributor has no
    provider. The node keeps what it runs and
    `node_status.held_reason` says why. A newer revision (or a rollback) that does not have the problem
    replaces the hold: it is an ordinary offer."""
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
    async with d.db.connection() as conn, conn.transaction():
        revoked = await d.secrets.revoked(conn, snapshot)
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


async def _send(d: Distributor, session: Session, snapshot: SetSnapshot, context: grpc.aio.ServicerContext) -> float | None:
    """Writes `snapshot` and returns its apply deadline; None when it was held back or cannot be built."""
    if await _held(d, session, snapshot):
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


async def _result(d: Distributor, session: Session, result: pb.ApplyResult, context: grpc.aio.ServicerContext) -> tuple[bool, float | None]:
    """(matched, apply deadline). Not matched: another snapshot id, ignored. Matched: the deadline
    of the waiting snapshot when it was sent now, else None."""
    in_flight = session.in_flight
    if in_flight is None or result.attempted_snapshot_id != in_flight.snapshot_id:
        log("apply_result_unexpected", level="warn", node_id=session.node_id, snapshot_id=result.attempted_snapshot_id[:128])
        return (False, None)
    await d.status.result(session, in_flight, result)
    d.poke_if_cohort(session)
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


async def _run(d: Distributor, session: Session, messages: AsyncIterator[pb.NodeMessage], context: grpc.aio.ServicerContext) -> None:
    """Returns when the node ends the stream; raises Close for every other end. The timers are
    checked on every turn, so a node that keeps sending cannot hold them off."""
    loop = asyncio.get_running_loop()
    reading: asyncio.Task[pb.NodeMessage] | None = None
    waiting: asyncio.Task[tuple[str, Any]] | None = None
    try:
        apply_deadline: float | None = None
        # The node's own desired snapshot from the set's plan (C3 §9); none offers nothing.
        current = await d.consumer.plan_for(session.set_id)
        snapshot = current.desired(session.node_id) if current is not None else None
        if snapshot is not None:
            apply_deadline = await _offer(d, session, snapshot, context)
        now = loop.time()
        next_beat, idle_deadline, sequence = now + sessions.HEARTBEAT_SECONDS, now + sessions.IDLE_TIMEOUT_SECONDS, 0
        expiry = now + session.seconds_to_expiry()
        while True:
            now = loop.time()
            if now >= expiry:
                raise Close(grpc.StatusCode.UNAUTHENTICATED, "certificate_expired")
            if apply_deadline is not None and now >= apply_deadline:
                raise Close(grpc.StatusCode.DEADLINE_EXCEEDED, "apply_timeout")
            if now >= idle_deadline:
                raise Close(grpc.StatusCode.UNAVAILABLE, "heartbeat_timeout")
            if now >= next_beat:
                sequence += 1
                await _write(context, pb.ControlMessage(heartbeat=pb.Heartbeat(sequence=sequence)))
                next_beat = now + sessions.HEARTBEAT_SECONDS
            if session.retry is not None and session.in_flight is None and now >= session.retry_at:
                retry, session.retry = session.retry, None
                apply_deadline = await _send(d, session, retry, context)
            if waiting is None:
                waiting = asyncio.create_task(session.events.get())
            if reading is None:
                reading = asyncio.create_task(_next(messages))
            retry_at = session.retry_at if session.retry is not None and session.in_flight is None else float("inf")
            deadline = min(next_beat, idle_deadline, expiry, retry_at, apply_deadline if apply_deadline is not None else float("inf"))
            await asyncio.wait({waiting, reading}, timeout=max(0.0, deadline - loop.time()), return_when=asyncio.FIRST_COMPLETED)
            # Control events first: a close or a snapshot is never starved by a chatty node.
            if waiting.done():
                kind, value = waiting.result()
                waiting = None
                if kind == "close":
                    raise value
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
    finally:
        await _cancel(waiting, reading)


async def serve(settings: Settings) -> None:
    """Runs until SIGTERM or SIGINT."""
    distributor = Distributor(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    await distributor.start()
    try:
        await stop.wait()
    finally:
        await distributor.stop()
