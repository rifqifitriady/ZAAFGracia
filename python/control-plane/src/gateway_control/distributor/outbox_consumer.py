"""Outbox consumer and wake-up (C2 spec §7.3).

Wakes on `NOTIFY gateway_control_outbox` (sent by publish and by fence) and every 5 s; a poll also
runs right after every (re)connect of the LISTEN connection, so a notification lost while it was down
costs at most one reconnect. Each pass claims undelivered rows in transactions of up to
`CLAIM_LIMIT`; per set it builds and verifies the newest snapshot, installs it in memory, stamps
`delivered_at` and commits; only then does fan-out of that transaction's sets start. `delivered_at`
means the distributor took responsibility, not that a node acknowledged. Rows it cannot deliver
(digest mismatch) stay undelivered; `claim(after=...)` steps past them so they never hide other sets.

The database, not `cache`, decides what is sent (spec §6, §7.3). A pass installs the snapshot it
just read from `revisions` whatever the cache held, and every pass reconciles each cached set against
`(epoch, newest generation, sha)` in the database: a fence, and a restore that removed revisions,
both reach the cache and are fanned out. A new stream always gets a snapshot read from the database.
So after a restore the restored history is what nodes are offered, and a fence makes it win.
At the end of every pass, each set whose cached snapshot the pass replaced or dropped is reported
through `retract`, so a stream's pending D3 retry of any other revision is cancelled: a retry
never resends a revision a restore removed (review N1).

Memory: `cache` holds one snapshot per deployment set, nothing else grows with the outbox.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from uuid import UUID

import psycopg

from gateway_control.distributor import snapshots
from gateway_control.distributor.snapshots import DigestMismatch, SetSnapshot, load_current
from gateway_control.logs import log
from gateway_control.store import outbox as outbox_store
from gateway_control.store.pool import Database

POLL_SECONDS = 5.0
CLAIM_LIMIT = 100
REGISTRY_CHANNEL = "gateway_control_registry"
LISTEN_RETRY_SECONDS = 1.0
LISTEN_CONNECT_TIMEOUT_SECONDS = 10


class OutboxConsumer:
    """`publish(snapshot)` fans a new snapshot out to the set's streams. `retract(set_id, current)`
    reports, once per pass, a set whose cached snapshot the pass replaced or dropped, with what the
    cache now holds (None: dropped). `on_registry(node_id)` hears registry changes. `listen=False`
    (a test hook) drops the LISTEN connection, leaving the poll."""

    def __init__(
        self,
        db: Database,
        dsn: str,
        publish: Callable[[SetSnapshot], None],
        *,
        retract: Callable[[UUID, SetSnapshot | None], None] = lambda _set_id, _current: None,
        on_registry: Callable[[str], None] = lambda _node_id: None,
        listen: bool = True,
    ) -> None:
        self.db = db
        self.dsn = dsn
        self.publish = publish
        self.retract = retract
        self.on_registry = on_registry
        self.listen = listen
        self.cache: dict[UUID, SetSnapshot] = {}
        self.listening = False
        self._wake = asyncio.Event()

    def wake(self) -> None:
        self._wake.set()

    def _fan_out(self, built: Iterable[SetSnapshot]) -> None:
        """Offers each set's snapshot just read from the database. One failing set does not stop the others."""
        for snapshot in built:
            try:
                self.publish(snapshot)
            except Exception as error:  # noqa: BLE001 - its rows are delivered; the next change resends
                log("fanout_failed", level="error", set_id=snapshot.set_id, reason=type(error).__name__)

    async def snapshot_for(self, set_id: UUID) -> SetSnapshot | None:
        """The set's newest snapshot for a new stream, as the database holds it now (spec §7.3), so
        a restore is seen at once. It first reads only (epoch, generation, sha) and returns the
        cached snapshot when that matches; only a miss reads, hashes and parses the document (review
        N2: a reconnect storm must not do that once per Hello). It fills the cache only for a set not
        cached yet: replacing an entry is the pass's job, so a lookup that read before a pass can
        never put its older read back."""
        cached = self.cache.get(set_id)
        try:
            async with self.db.connection() as conn, conn.transaction():
                key = (await snapshots.current_keys(conn, [set_id])).get(set_id)
                if key is None:
                    return None
                if cached is not None and cached.key == key:
                    return cached
                snapshot = await load_current(conn, set_id)
        except DigestMismatch as error:
            log("revision_digest_mismatch", level="error", set_id=error.set_id, generation=error.generation)
            return None
        if snapshot is not None:
            self.cache.setdefault(set_id, snapshot)
        return snapshot

    async def run_pass(self) -> None:
        # Sets whose cached snapshot this pass replaced or dropped. They are reported once, at the end,
        # against what the cache then holds: a claim that read before a stream's own lookup can put an
        # older snapshot in the cache, and the reconcile below puts the newer one back before then.
        changed: set[UUID] = set()
        try:
            await self._claim_all(changed)
            # A fence changes no outbox row, and a restore can remove revisions: reconcile every
            # cached set against the database. The cache already holds this pass's snapshots, so a
            # fence committed meanwhile keeps the newest generation.
            await self._reconcile(changed)
        finally:
            self._retract(changed)

    def _retract(self, changed: Iterable[UUID]) -> None:
        for set_id in changed:
            try:
                self.retract(set_id, self.cache.get(set_id))
            except Exception as error:  # noqa: BLE001 - one set must not stop the others
                log("retract_failed", level="error", set_id=set_id, reason=type(error).__name__)

    def _install(self, set_id: UUID, snapshot: SetSnapshot | None, changed: set[UUID]) -> None:
        previous = self.cache.get(set_id)
        if snapshot is None:
            self.cache.pop(set_id, None)
        else:
            self.cache[set_id] = snapshot
        if (previous.key if previous is not None else None) != (snapshot.key if snapshot is not None else None):
            changed.add(set_id)

    async def _claim_all(self, changed: set[UUID]) -> None:
        after = 0
        while True:
            # Every set built in this transaction is fanned out, even when a stream lookup already
            # cached the same snapshot: a stream that opened before it existed still needs it.
            built: list[SetSnapshot] = []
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
                    # The database wins, even over a cached higher generation (a restore).
                    self._install(set_id, snapshot, changed)
                    count = await outbox_store.mark_delivered(conn, set_id, snapshot.generation)
                    log("outbox_processed", set_id=set_id, generation=snapshot.generation, count=count)
                    built.append(snapshot)
            # Committed: these rows are delivered, so fan out now, before a later transaction can fail.
            self._fan_out(built)

    async def _reconcile(self, changed: set[UUID]) -> None:
        """Replaces each cached snapshot whose (epoch, generation, sha) is no longer the database's,
        and fans the replacement out; drops a set with no revision left, or whose newest fails the
        digest check (nothing is sent for it)."""
        cached = list(self.cache)
        if not cached:
            return
        replaced: list[SetSnapshot] = []
        async with self.db.connection() as conn, conn.transaction():
            keys = await snapshots.current_keys(conn, cached)
            for set_id in cached:
                key = keys.get(set_id)
                if key is not None and key == self.cache[set_id].key:
                    continue
                try:
                    snapshot = None if key is None else await load_current(conn, set_id)
                except DigestMismatch as error:
                    log("revision_digest_mismatch", level="error", set_id=error.set_id, generation=error.generation)
                    snapshot = None
                self._install(set_id, snapshot, changed)
                if snapshot is not None:
                    replaced.append(snapshot)
        self._fan_out(replaced)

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
