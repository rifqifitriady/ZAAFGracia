"""Outbox consumer and wake-up (C2 spec §7.3).

Wakes on `NOTIFY gateway_control_outbox` (sent by publish and by fence) and every 5 s; a poll also
runs right after every (re)connect of the LISTEN connection, so a notification lost while it was down
costs at most one reconnect. Each pass claims undelivered rows in transactions of up to
`CLAIM_LIMIT`; per set it builds and verifies the newest snapshot, installs it in memory, stamps
`delivered_at` and commits; only then does fan-out of that transaction's sets start. `delivered_at`
means the distributor took responsibility, not that a node acknowledged. Rows it cannot deliver
(digest mismatch) stay undelivered; `claim(after=...)` steps past them so they never hide other sets.

Memory: `cache` holds one snapshot per deployment set, nothing else grows with the outbox.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from uuid import UUID

import psycopg

from gateway_control.distributor.snapshots import DigestMismatch, SetSnapshot, load_current
from gateway_control.logs import log
from gateway_control.store import epochs as epochs_store
from gateway_control.store import outbox as outbox_store
from gateway_control.store.pool import Database

POLL_SECONDS = 5.0
CLAIM_LIMIT = 100
REGISTRY_CHANNEL = "gateway_control_registry"
LISTEN_RETRY_SECONDS = 1.0
LISTEN_CONNECT_TIMEOUT_SECONDS = 10


class OutboxConsumer:
    """`publish(snapshot)` fans a new snapshot out to the set's streams. `on_registry(node_id)` hears
    registry changes. `listen=False` (a test hook) drops the LISTEN connection, leaving the poll."""

    def __init__(
        self,
        db: Database,
        dsn: str,
        publish: Callable[[SetSnapshot], None],
        *,
        on_registry: Callable[[str], None] = lambda _node_id: None,
        listen: bool = True,
    ) -> None:
        self.db = db
        self.dsn = dsn
        self.publish = publish
        self.on_registry = on_registry
        self.listen = listen
        self.cache: dict[UUID, SetSnapshot] = {}
        self.listening = False
        self._wake = asyncio.Event()

    def wake(self) -> None:
        self._wake.set()

    def _install(self, snapshot: SetSnapshot) -> bool:
        """Keeps the newest snapshot per set; True when it replaced something older."""
        current = self.cache.get(snapshot.set_id)
        if current is not None and (current.epoch, current.generation) >= (snapshot.epoch, snapshot.generation):
            return False
        self.cache[snapshot.set_id] = snapshot
        return True

    def _fan_out(self, set_ids: Iterable[UUID]) -> None:
        """Offers each set's newest snapshot. One failing set does not stop the others."""
        for set_id in set_ids:
            try:
                self.publish(self.cache[set_id])
            except Exception as error:  # noqa: BLE001 - its rows are delivered; the next change resends
                log("fanout_failed", level="error", set_id=set_id, reason=type(error).__name__)

    async def snapshot_for(self, set_id: UUID) -> SetSnapshot | None:
        """The set's newest snapshot for a new stream, rebuilt from `revisions` when not cached."""
        cached = self.cache.get(set_id)
        if cached is not None:
            return cached
        try:
            async with self.db.connection() as conn, conn.transaction():
                snapshot = await load_current(conn, set_id)
        except DigestMismatch as error:
            log("revision_digest_mismatch", level="error", set_id=error.set_id, generation=error.generation)
            return None
        if snapshot is not None:
            self._install(snapshot)
        return self.cache.get(set_id)

    async def run_pass(self) -> None:
        after = 0
        while True:
            # Every set built in this transaction is fanned out, even when a stream lookup already
            # cached the same snapshot: a stream that opened before it existed still needs it.
            built: list[UUID] = []
            async with self.db.connection() as conn, conn.transaction():
                items = await outbox_store.claim(conn, CLAIM_LIMIT, after=after)
                if not items:
                    break
                after = items[-1].id
                # The newest revision of each set covers every claimed generation of it.
                for set_id in dict.fromkeys(item.set_id for item in items):
                    try:
                        snapshot = await load_current(conn, set_id)
                    except DigestMismatch as error:
                        # The rows stay undelivered; nothing is sent for this set.
                        log("revision_digest_mismatch", level="error", set_id=error.set_id, generation=error.generation)
                        continue
                    if snapshot is None:
                        continue
                    self._install(snapshot)
                    count = await outbox_store.mark_delivered(conn, set_id, snapshot.generation)
                    log("outbox_processed", set_id=set_id, generation=snapshot.generation, count=count)
                    built.append(set_id)
            # Committed: these rows are delivered, so fan out now, before a later transaction can fail.
            self._fan_out(built)
        # A fence changes no outbox row: re-read the epochs of every cached set. The cache already
        # holds this pass's snapshots, so a fence committed meanwhile keeps the newest generation.
        if self.cache:
            async with self.db.connection() as conn, conn.transaction():
                epochs = await epochs_store.for_sets(conn, list(self.cache))
            self._fan_out(
                [set_id for set_id, epoch in epochs.items() if self._install(self.cache[set_id].with_epoch(epoch))]
            )

    async def _idle(self, stop: asyncio.Event) -> None:
        """Returns on a wake-up, on `stop`, or after `POLL_SECONDS`."""
        waits = [asyncio.ensure_future(self._wake.wait()), asyncio.ensure_future(stop.wait())]
        try:
            await asyncio.wait(waits, timeout=POLL_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
            await asyncio.gather(*waits, return_exceptions=True)

    async def run(self, stop: asyncio.Event) -> None:
        """Passes on every wake-up and every `POLL_SECONDS`, until `stop` is set."""
        listener = asyncio.create_task(self._listen(stop)) if self.listen else None
        try:
            while not stop.is_set():
                self._wake.clear()
                try:
                    await self.run_pass()
                except Exception as error:  # noqa: BLE001 - a database outage must not end the consumer
                    log("outbox_pass_failed", level="error", reason=type(error).__name__)
                await self._idle(stop)
        finally:
            if listener is not None:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)

    def _registry_changed(self, node_id: str) -> None:
        try:
            self.on_registry(node_id)
        except Exception as error:  # noqa: BLE001 - the 60 s re-check still covers this node
            log("registry_callback_failed", level="error", node_id=node_id, reason=type(error).__name__)

    async def _listen(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                async with await psycopg.AsyncConnection.connect(
                    self.dsn, autocommit=True, connect_timeout=LISTEN_CONNECT_TIMEOUT_SECONDS
                ) as conn:
                    await conn.execute(f"LISTEN {outbox_store.CHANNEL}")
                    await conn.execute(f"LISTEN {REGISTRY_CHANNEL}")
                    self.listening = True
                    self.wake()  # notifications sent while not listening are covered by a poll
                    async for notify in conn.notifies():
                        if notify.channel == REGISTRY_CHANNEL:
                            self._registry_changed(notify.payload)
                        else:
                            self.wake()
            except Exception as error:  # noqa: BLE001 - reconnect; never log the DSN or the message
                log("listen_failed", level="warn", reason=type(error).__name__)
            finally:
                self.listening = False
            await asyncio.sleep(LISTEN_RETRY_SECONDS)
