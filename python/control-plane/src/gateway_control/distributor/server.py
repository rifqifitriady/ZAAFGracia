"""The control plane's distributor process (C2 spec §5.2, §7): the database side of the stream server.

`Distributor` is the host of `gateway_distributor.server.DistributorCore`, which owns the gRPC server
and every stream (K1 spec §4.3). This module keeps what needs the database: the pool, the outbox
consumer that builds each set's rollout plan, the rollout monitor, the registry of nodes, the status
writes, and the periodic work (`last_seen_at`, registration re-check).

Startup: open the pool (min 2, max 5); mark every node disconnected and restart every soak; drain the
outbox backlog; start the rollout monitor; LISTEN; bind gRPC with a required client certificate; serve health. Shutdown closes every stream
with `UNAVAILABLE shutting_down` and waits for each stream's last status write.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import UUID

from gateway_control import plan
from gateway_control.distributor import status as status_writes
from gateway_control.distributor.credential_consumer import CredentialConsumer
from gateway_control.distributor.outbox_consumer import OutboxConsumer
from gateway_control.distributor.plan_cache import SetPlan
from gateway_control.distributor.rollout_monitor import RolloutMonitor, utc_now
from gateway_control.distributor.secret_provider import ManagedSecrets, SecretProvider
from gateway_control.distributor.status import StatusWriter
from gateway_control.logs import log
from gateway_control.secret_keys import FileKeyWrap
from gateway_control.settings import Settings, load_keks
from gateway_control.store import node_identities as identities_store
from gateway_control.store import node_status as status_store
from gateway_control.store import rollouts as rollouts_store
from gateway_control.store.pool import Database

from gateway_distributor.server import DistributorCore, ListenConfig, ListenUnavailable
from gateway_distributor.sessions import Session, SessionRegistry

__all__ = ["Distributor", "ListenUnavailable", "serve"]

POOL_MIN = 2
POOL_MAX = 5
REGISTRY_RECHECK_SECONDS = 60.0
# Startup waits this long for the LISTEN connection before binding (spec §7.1 order); if it is not
# up by then the bind goes ahead, and the consumer's poll after it connects covers the gap.
LISTEN_WAIT_SECONDS = 10.0


class Distributor:
    """`listen=False` is the consumer's test hook: no LISTEN connection, only the 5 s poll. `clock`
    is the rollout monitor's (tests drive the soak with it).

    The distributor is the core's `NodeRegistry` (`registered_set`), `SnapshotSource` (through the
    consumer's `current`) and `StatusSink` (`status`)."""

    def __init__(self, settings: Settings, *, listen: bool = True, clock: Callable[[], datetime] = utc_now) -> None:
        assert settings.distributor is not None
        self.settings = settings
        self.config = settings.distributor
        self.db = Database(settings.dsn, min_size=POOL_MIN, max_size=POOL_MAX)
        self.sessions = SessionRegistry()
        self.status = StatusWriter(self.db, after=self.poke_if_cohort)
        self.secrets: SecretProvider | None = (
            ManagedSecrets(FileKeyWrap(load_keks(settings.secrets), settings.secrets.active), self.db) if settings.secrets is not None else None
        )
        # The credential lanes of every stream; the key-encryption key opens the verifier keys.
        self.credentials = CredentialConsumer(
            self.db, self.secrets.key_wrap if isinstance(self.secrets, ManagedSecrets) else None, self.sessions
        )
        self.consumer = OutboxConsumer(
            self.db,
            settings.dsn,
            self.sessions.offer,
            retract=self._retract,
            on_registry=self._registry_changed,
            on_credentials=self.credentials.wake,
            listen=listen,
            secrets=self.secrets,
        )
        self.monitor = RolloutMonitor(self.db, self.sessions, self.consumer.cache, self.consumer.wake, clock=clock)
        self.core = DistributorCore(
            ListenConfig(
                host=self.config.host,
                port=self.config.port,
                health_host=self.config.health_host,
                health_port=self.config.health_port,
                tls_cert_file=self.config.tls_cert_file,
                tls_key_file=self.config.tls_key_file,
                client_ca_file=self.config.client_ca_file,
            ),
            source=self.consumer,
            registry=self,
            status=self.status,
            secrets=self.secrets,
            sessions=self.sessions,
            lanes=self.credentials,
            ready_reasons=self._database_reasons,
        )
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._rechecks: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int | None:
        return self.core.port

    @property
    def health_port(self) -> int | None:
        return self.core.health_port

    @property
    def stopping(self) -> bool:
        return self.core.stopping

    @property
    def _streams(self) -> frozenset[asyncio.Task[Any]]:
        return self.core.open_streams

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
                asyncio.create_task(self.credentials.run(self._stop)),
                asyncio.create_task(self._maintenance()),
            ]
            if self.consumer.listen:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + LISTEN_WAIT_SECONDS
                while not self.consumer.listening and loop.time() < deadline:
                    await asyncio.sleep(0.01)
            await self.core.start()
        except BaseException:
            await self.stop()
            raise
        log("distributor_listening", port=self.port)

    async def _database_reasons(self) -> list[str]:
        return [] if await self.db.ping() else ["database_unavailable"]

    async def stop(self) -> None:
        """Closes every stream with `UNAVAILABLE shutting_down`, waits up to the grace period for
        their handlers, then stops the server (cancelling streams still waiting for Hello) and the
        health endpoint (the core), then the background tasks and the pool. Safe to call more than once."""
        self._stop.set()
        await self.core.stop()
        tasks = [*self._tasks, *self._rechecks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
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
        self.core.close_unregistered(open_sessions, registered)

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
