"""Outbox consumer and wake-up (C2 spec §7.3, C3 spec §9).

Wakes on `NOTIFY gateway_control_outbox` (sent by publish, rollback, fence and every rollout
transition) and every 5 s; a poll also runs right after every (re)connect of the LISTEN connection,
so a notification lost while it was down costs at most one reconnect. Each pass claims undelivered
rows in transactions of up to `CLAIM_LIMIT`; per set it builds and verifies the set's plan (the
newest rollout with its target and baseline snapshots), installs it in memory, stamps
`delivered_at` and commits; only then does fan-out of that transaction's sets start. `delivered_at`
means the distributor took responsibility, not that a node acknowledged. Rows it cannot deliver
(digest mismatch) stay undelivered; `claim(after=...)` steps past them so they never hide other sets.

The database, not `cache`, decides what is sent (spec §6, §7.3). A pass installs the plan it just
read whatever the cache held, and every pass reconciles each cached set against its plan key
`(epoch, rollout id, rollout version, target generation, target sha)` in the database: a fence, a
rollout state change (NOTIFY without an outbox row) and a restore that removed revisions all reach
the cache and are fanned out. A new stream always gets a plan read from the database. So after a
restore the restored history is what nodes are offered, and a fence makes it win. At the end of
every pass, each set whose cached plan the pass replaced or dropped is reported through `retract`,
so a stream's pending D3 retry of any revision other than its node's desired one is cancelled: a
retry never resends a revision a restore removed.

Memory: `cache` holds one plan (at most two documents) per deployment set, nothing else grows with
the outbox.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from uuid import UUID

import psycopg

from gateway_control.distributor import plan_cache
from gateway_control.distributor.plan_cache import DigestMismatch, SetPlan, load_plan
from gateway_control.distributor.secret_provider import SecretProvider
from gateway_control.logs import log
from gateway_control.store import outbox as outbox_store
from gateway_control.store.pool import Connection, Database

POLL_SECONDS = 5.0
CLAIM_LIMIT = 100
REGISTRY_CHANNEL = "gateway_control_registry"
CREDENTIALS_CHANNEL = "gateway_control_credentials"  # a credential change (store/credentials.py)
LISTEN_RETRY_SECONDS = 1.0
LISTEN_CONNECT_TIMEOUT_SECONDS = 10


class OutboxConsumer:
    """`publish(plan)` fans a new plan out to the set's streams (each gets its node's desired
    snapshot). `retract(set_id, current)` reports, once per pass, a set whose cached plan the pass
    replaced or dropped, with what the cache now holds (None: dropped). `on_registry(node_id)` hears
    registry changes.
    `listen=False` (a test hook) drops the LISTEN connection, leaving the poll."""

    def __init__(
        self,
        db: Database,
        dsn: str,
        publish: Callable[[SetPlan], None],
        *,
        retract: Callable[[UUID, SetPlan | None], None] = lambda _set_id, _current: None,
        on_registry: Callable[[str], None] = lambda _node_id: None,
        on_credentials: Callable[[], None] = lambda: None,
        listen: bool = True,
        secrets: SecretProvider | None = None,
    ) -> None:
        self.db = db
        self.dsn = dsn
        self.publish = publish
        self.retract = retract
        self.on_registry = on_registry
        self.on_credentials = on_credentials
        self.listen = listen
        self.secrets = secrets
        self.cache: dict[UUID, SetPlan] = {}
        self.listening = False
        self._wake = asyncio.Event()

    def wake(self) -> None:
        self._wake.set()

    def _fan_out(self, built: Iterable[SetPlan]) -> None:
        """Offers each set's plan just read from the database. One failing set does not stop the others."""
        for built_plan in built:
            try:
                self.publish(built_plan)
            except Exception as error:  # noqa: BLE001 - its rows are delivered; the next change resends
                log("fanout_failed", level="error", set_id=built_plan.set_id, reason=type(error).__name__)

    async def _load(self, conn: Connection, set_id: UUID) -> SetPlan | None:
        """`load_plan`, then the pins of the plan's snapshots when the distributor has a provider."""
        loaded = await load_plan(conn, set_id)
        if loaded is not None and self.secrets is not None:
            loaded = await self.secrets.attach(conn, loaded)
        return loaded

    async def current(self, set_id: UUID) -> SetPlan | None:
        """`SnapshotSource.current` (`gateway_distributor.interfaces`): the set's plan for a new stream."""
        return await self.plan_for(set_id)

    async def plan_for(self, set_id: UUID) -> SetPlan | None:
        """The set's plan for a new stream, as the database holds it now (spec §7.3), so a restore
        is seen at once. It first reads only the plan key and returns the cached plan when that
        matches; only a miss reads, hashes and parses the documents (a reconnect storm
        must not do that once per Hello). It fills the cache only for a set not cached yet:
        replacing an entry is the pass's job, so a lookup that read before a pass can never put its
        older read back."""
        cached = self.cache.get(set_id)
        try:
            async with self.db.connection() as conn, conn.transaction():
                key = (await plan_cache.plan_keys(conn, [set_id])).get(set_id)
                if key is None:
                    return None
                if cached is not None and cached.key == key:
                    return cached
                loaded = await self._load(conn, set_id)
        except DigestMismatch as error:
            log(error.event, level="error", set_id=error.set_id, generation=error.generation)
            return None
        if loaded is not None:
            self.cache.setdefault(set_id, loaded)
        return loaded

    async def run_pass(self) -> None:
        # Sets whose cached plan this pass replaced or dropped. They are reported once, at the end,
        # against what the cache then holds: a claim that read before a stream's own lookup can put an
        # older plan in the cache, and the reconcile below puts the newer one back before then.
        changed: set[UUID] = set()
        try:
            await self._claim_all(changed)
            # A fence and a rollout transition change no outbox row, and a restore can remove
            # revisions: reconcile every cached set against the database. The cache already holds
            # this pass's plans, so a fence committed meanwhile keeps the newest generation.
            await self._reconcile(changed)
        finally:
            self._retract(changed)

    def _retract(self, changed: Iterable[UUID]) -> None:
        for set_id in changed:
            try:
                self.retract(set_id, self.cache.get(set_id))
            except Exception as error:  # noqa: BLE001 - one set must not stop the others
                log("retract_failed", level="error", set_id=set_id, reason=type(error).__name__)

    def _install(self, set_id: UUID, new: SetPlan | None, changed: set[UUID]) -> None:
        previous = self.cache.get(set_id)
        if new is None:
            self.cache.pop(set_id, None)
        else:
            self.cache[set_id] = new
        if (previous.key if previous is not None else None) != (new.key if new is not None else None):
            changed.add(set_id)

    async def _claim_all(self, changed: set[UUID]) -> None:
        after = 0
        while True:
            # Every set built in this transaction is fanned out, even when a stream lookup already
            # cached the same plan: a stream that opened before it existed still needs it.
            built: list[SetPlan] = []
            async with self.db.connection() as conn, conn.transaction():
                items = await outbox_store.claim(conn, CLAIM_LIMIT, after=after)
                if not items:
                    break
                after = items[-1].id
                # The plan of the newest rollout covers every claimed generation of the set.
                for set_id in dict.fromkeys(item.set_id for item in items):
                    try:
                        loaded = await self._load(conn, set_id)
                    except DigestMismatch as error:
                        # The rows stay undelivered; nothing is sent for this set.
                        log(error.event, level="error", set_id=error.set_id, generation=error.generation)
                        continue
                    if loaded is None:
                        continue
                    # The database wins, even over a cached higher generation (a restore).
                    self._install(set_id, loaded, changed)
                    count = await outbox_store.mark_delivered(conn, set_id, loaded.target.generation)
                    log("outbox_processed", set_id=set_id, generation=loaded.target.generation, count=count)
                    built.append(loaded)
            # Committed: these rows are delivered, so fan out now, before a later transaction can fail.
            self._fan_out(built)

    async def _reconcile(self, changed: set[UUID]) -> None:
        """Replaces each cached plan whose key is no longer the database's, and fans the replacement
        out; drops a set with no rollout left, or whose target or baseline fails the digest check
        (nothing is sent for it)."""
        cached = list(self.cache)
        if not cached:
            return
        replaced: list[SetPlan] = []
        async with self.db.connection() as conn, conn.transaction():
            keys = await plan_cache.plan_keys(conn, cached)
            for set_id in cached:
                key = keys.get(set_id)
                if key is not None and key == self.cache[set_id].key:
                    continue
                try:
                    loaded = None if key is None else await self._load(conn, set_id)
                except DigestMismatch as error:
                    log(error.event, level="error", set_id=error.set_id, generation=error.generation)
                    loaded = None
                self._install(set_id, loaded, changed)
                if loaded is not None:
                    replaced.append(loaded)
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

    def _credentials_changed(self) -> None:
        try:
            self.on_credentials()
        except Exception as error:  # noqa: BLE001 - the 5 s read of the heads still covers it
            log("credentials_callback_failed", level="error", reason=type(error).__name__)

    async def _listen(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                async with await psycopg.AsyncConnection.connect(
                    self.dsn, autocommit=True, connect_timeout=LISTEN_CONNECT_TIMEOUT_SECONDS
                ) as conn:
                    await conn.execute(f"LISTEN {outbox_store.CHANNEL}")
                    await conn.execute(f"LISTEN {REGISTRY_CHANNEL}")
                    await conn.execute(f"LISTEN {CREDENTIALS_CHANNEL}")
                    self.listening = True
                    self.wake()  # notifications sent while not listening are covered by a poll
                    self._credentials_changed()
                    async for notify in conn.notifies():
                        if notify.channel == REGISTRY_CHANNEL:
                            self._registry_changed(notify.payload)
                        elif notify.channel == CREDENTIALS_CHANNEL:
                            self._credentials_changed()
                        else:
                            self.wake()
            except Exception as error:  # noqa: BLE001 - reconnect; never log the DSN or the message
                log("listen_failed", level="warn", reason=type(error).__name__)
            finally:
                self.listening = False
            await asyncio.sleep(LISTEN_RETRY_SECONDS)
