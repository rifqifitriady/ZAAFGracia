"""The ledger: one ConfigMap, one entry per set, written before anything is sent (K1 design 8.3).

The entry says which `(epoch, generation)` a set's current content has, so a restart or a new leader
continues the numbering a node already holds. Only the leader writes, always as a compare-and-swap on
the ConfigMap's `resourceVersion`, and only after `may_write()` (the Lease check) says yes. The ConfigMap
is pre-created by the manifests; the controller never creates it.

Numbering: a new entry starts at `max(wall seconds, highest reported epoch + 1)` with generation 1; a
change of content, of the secret binding or of the lease is `generation + 1` in the same epoch.

Recovery handles a ledger that fell behind the nodes (reset, restored, edited). It has three triggers:
a node's `Hello` (`observe(..., "hello")`), a CAS conflict whose re-read entry is below this leader's own
last write, and a NACK `EPOCH_STALE`, `GENERATION_STALE` or `GENERATION_CONFLICT` for a revision this
leader allocated (`observe(..., "nack")`). The remedy is the same for each: epoch `highest reported + 1`
with generation 1, accepted only while that epoch is at most one day of seconds above the wall clock.
`fence` writes an epoch explicitly for the case the bound refuses.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from gateway_controller.kube import CONFIG_MAPS, ApiError, ApiUnavailable, Conflict, KubeApi
from gateway_controller.logs import log
from gateway_controller.metrics import ControllerMetrics

OWNER = "kubernetes"
ENTRY_VERSION = 1
ONE_DAY = 86400
MAX_EPOCH = 2**63 - 1  # the node's cap on an epoch
MAX_OBJECT_BYTES = 1_048_576  # a ConfigMap
MAX_ATTEMPTS = 4
HEX64_RE = re.compile(r"^([0-9a-f]{64})?$")
Trigger = Literal["hello", "conflict", "nack"]


class LedgerUnavailable(Exception):
    """The ledger cannot be read or written now; the source is unhealthy until it can."""


class LedgerCorrupt(LedgerUnavailable):
    """An entry for a set does not parse. Only `fence` replaces it."""


class NotLeader(Exception):
    """The Lease check refused a write."""


class EpochBound(Exception):
    """The epoch recovery would write is more than one day above the wall clock; use `fence`."""


class ForeignEntry(Exception):
    """The entry names another installation or cluster."""


class LedgerFull(LedgerUnavailable):
    """The ConfigMap would pass its size limit."""


@dataclass(frozen=True)
class Revision:
    """What a node reports as its active revision for a set, and what an entry says."""

    epoch: int
    generation: int
    sha256: str  # content, 64 hex; "" when unknown

    def ahead_of(self, other: Revision) -> bool:
        """True when this revision could not have been allocated from `other`'s numbering: a higher
        epoch, the same epoch and a higher generation, or the same revision with other content."""
        if self.epoch != other.epoch:
            return self.epoch > other.epoch
        if self.generation != other.generation:
            return self.generation > other.generation
        return bool(self.sha256) and bool(other.sha256) and self.sha256 != other.sha256


@dataclass(frozen=True)
class Entry:
    installation: str
    cluster_id: str
    gateway_namespace: str
    gateway_name: str
    gateway_uid: str
    epoch: int
    generation: int
    content_sha256: str
    secrets_sha256: str
    lease_seconds: int
    updated_at: str
    retired_at: str | None = None

    @property
    def revision(self) -> Revision:
        return Revision(self.epoch, self.generation, self.content_sha256)

    def to_json(self) -> str:
        document: dict[str, Any] = {
            "v": ENTRY_VERSION,
            "owner": OWNER,
            "installation": self.installation,
            "cluster_id": self.cluster_id,
            "gateway": {"namespace": self.gateway_namespace, "name": self.gateway_name, "uid": self.gateway_uid},
            "epoch": self.epoch,
            "generation": self.generation,
            "content_sha256": self.content_sha256,
            "secrets_sha256": self.secrets_sha256,
            "lease_seconds": self.lease_seconds,
            "updated_at": self.updated_at,
        }
        if self.retired_at is not None:
            document["retired_at"] = self.retired_at
        return json.dumps(document, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def parse(text: Any) -> Entry:
        """Raises `LedgerCorrupt` for anything that is not a version 1 entry."""
        try:
            raw = json.loads(text)
            gateway = raw["gateway"]
            entry = Entry(
                installation=raw["installation"],
                cluster_id=raw["cluster_id"],
                gateway_namespace=gateway["namespace"],
                gateway_name=gateway["name"],
                gateway_uid=gateway.get("uid", ""),
                epoch=raw["epoch"],
                generation=raw["generation"],
                content_sha256=raw["content_sha256"],
                secrets_sha256=raw["secrets_sha256"],
                lease_seconds=raw["lease_seconds"],
                updated_at=raw["updated_at"],
                retired_at=raw.get("retired_at"),
            )
            ints = (entry.epoch, entry.generation, entry.lease_seconds)
            texts = (entry.installation, entry.cluster_id, entry.gateway_namespace, entry.gateway_name, entry.gateway_uid, entry.updated_at)
            valid = (
                raw.get("v") == ENTRY_VERSION
                and raw.get("owner") == OWNER
                and all(type(n) is int and n >= 0 for n in ints)
                and 1 <= entry.epoch <= MAX_EPOCH and entry.generation >= 1
                and all(isinstance(t, str) and len(t) <= 512 for t in texts)
                and all(isinstance(h, str) and HEX64_RE.fullmatch(h) for h in (entry.content_sha256, entry.secrets_sha256))
                and (entry.retired_at is None or (isinstance(entry.retired_at, str) and len(entry.retired_at) <= 64))
            )
        except (TypeError, KeyError, ValueError, AttributeError, RecursionError):  # RecursionError: a value nested too deep to read
            valid = False
        if not valid:
            raise LedgerCorrupt("a ledger entry does not parse")
        return entry


@dataclass(frozen=True)
class Want:
    """What the leader wants the set's entry to say."""

    gateway_namespace: str
    gateway_name: str
    gateway_uid: str
    content_sha256: str
    secrets_sha256: str
    lease_seconds: int


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_time(text: str) -> float | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class Ledger:
    def __init__(
        self,
        api: KubeApi,
        *,
        namespace: str,
        config_map: str,
        installation: str,
        cluster_id: str,
        may_write: Callable[[], bool],
        retention_seconds: int = ONE_DAY,
        wall: Callable[[], float] = time.time,
        metrics: ControllerMetrics | None = None,
    ) -> None:
        self._api = api
        self._namespace = namespace
        self._name = config_map
        self._installation = installation
        self._cluster_id = cluster_id
        self._may_write = may_write
        self._retention = retention_seconds
        self._wall = wall
        self._metrics = metrics
        self._lock = asyncio.Lock()
        self._object: dict[str, Any] | None = None
        self._entries: dict[UUID, Entry] = {}
        self._corrupt: set[UUID] = set()
        self._last: dict[UUID, Revision] = {}  # this leader's own last write, per set
        self._behind: dict[UUID, Revision] = {}  # a revision seen on a node that is ahead of the entry
        self.loaded = False

    # -- reading ---------------------------------------------------------------------------------

    async def load(self) -> None:
        """Reads the ConfigMap (on becoming leader, and after a conflict). Raises `LedgerUnavailable`."""
        try:
            obj = await self._api.get(CONFIG_MAPS.at(self._namespace), self._name)
        except (ApiError, ApiUnavailable) as error:
            self.loaded = False
            raise LedgerUnavailable("the ledger could not be read") from error
        self._take(obj)
        self.loaded = True

    async def ensure_loaded(self) -> None:
        """Reads the ConfigMap again when an earlier read failed and this replica may write. The read is made
        under the writers' lock, and a caller that waited finds the ledger loaded by the one before it.
        Raises `LedgerUnavailable`."""
        async with self._lock:
            if not self.loaded and self._may_write():
                await self.load()

    async def reload(self) -> None:
        """Reads the ConfigMap again whether or not it looks loaded, under the writers' lock (a replica that
        became the leader must not trust a copy it read in an earlier term). Raises `LedgerUnavailable`."""
        async with self._lock:
            await self.load()

    def unload(self) -> None:
        """Forgets what was read: a replica that stops leading never writes from an old view."""
        self._object, self._entries, self._corrupt = None, {}, set()
        self._last.clear()
        self._behind.clear()
        self.loaded = False

    def _take(self, obj: dict[str, Any]) -> None:
        self._object = obj
        entries: dict[UUID, Entry] = {}
        corrupt: set[UUID] = set()
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        for key, text in data.items():
            try:
                set_id = UUID(key)
            except ValueError:
                continue  # not ours to read
            try:
                entries[set_id] = Entry.parse(text)
            except LedgerCorrupt:
                corrupt.add(set_id)
        self._entries = entries
        self._corrupt = corrupt

    def entry(self, set_id: UUID) -> Entry | None:
        return self._entries.get(set_id)

    def entries(self) -> dict[UUID, Entry]:
        return dict(self._entries)

    def corrupt(self, set_id: UUID) -> bool:
        return set_id in self._corrupt

    # -- the three recovery triggers --------------------------------------------------------------

    def observe(self, set_id: UUID, reported: Revision, trigger: Trigger) -> bool:
        """A node reported `reported` (on `Hello`, or the active revision in a stale NACK). True, and
        the next `allocate` starts a new epoch, when it is ahead of the entry."""
        entry = self._entries.get(set_id)
        if entry is None or not reported.ahead_of(entry.revision):
            return False
        if reported.epoch > self._epoch_limit():
            # More than a day above the clock: not remembered (a node that left would otherwise block the set
            # until `fence`); while that node is connected, `allocate` is refused with `EpochBound`.
            if self._metrics is not None:
                self._metrics.ledger_behind_nodes.inc(trigger=trigger)
            log("ledger_epoch_refused", level="error", set_id=set_id, trigger=trigger, epoch=reported.epoch, generation=reported.generation)
            return True
        known = self._behind.get(set_id)
        if known is None or reported.ahead_of(known):
            self._behind[set_id] = reported
        if self._metrics is not None:
            self._metrics.ledger_behind_nodes.inc(trigger=trigger)
        log("ledger_behind_nodes", level="warn", set_id=set_id, trigger=trigger, epoch=reported.epoch, generation=reported.generation)
        return True

    # -- allocation ------------------------------------------------------------------------------

    async def allocate(self, set_id: UUID, want: Want, reported: Revision | None = None) -> Entry:
        """The entry for `want`, written first if the entry does not already say it. `reported` is the
        highest revision any connected node of the set reported, if any."""
        async with self._lock:
            reread = False
            for _ in range(MAX_ATTEMPTS):
                await self._ready()
                entry = self._entries.get(set_id)
                if set_id in self._corrupt:
                    raise LedgerCorrupt("the entry of this set does not parse; use fence")
                if entry is not None and (entry.installation != self._installation or entry.cluster_id != self._cluster_id):
                    raise ForeignEntry("the entry belongs to another installation")
                try:
                    updated = self._next(set_id, entry, want, reported)
                except EpochBound:
                    if reread:
                        raise
                    # An operator may have fenced the set since the last read: look once more before refusing.
                    reread = True
                    await self.load()
                    continue
                if updated is None:
                    assert entry is not None
                    return entry
                if await self._write(set_id, updated):
                    log("ledger_allocated", set_id=set_id, epoch=updated.epoch, generation=updated.generation, content_sha256=updated.content_sha256)
                    return updated
            raise LedgerUnavailable("the ledger kept changing under the leader")

    def _next(self, set_id: UUID, entry: Entry | None, want: Want, reported: Revision | None) -> Entry | None:
        """The entry to write, or None when `entry` already says what is wanted."""
        now = self._wall()
        stamp = _iso(now)
        top = reported
        behind = self._behind.get(set_id)
        if behind is not None and entry is not None and not behind.ahead_of(entry.revision):
            del self._behind[set_id]  # the entry caught up (a fence, a restore)
            behind = None
        if behind is not None and (top is None or behind.ahead_of(top)):
            top = behind
        recovering = behind is not None or (entry is not None and top is not None and top.ahead_of(entry.revision))
        if entry is None:
            floor = int(now)
            epoch = max(floor, top.epoch + 1) if top is not None else floor
            if epoch > self._epoch_limit():
                raise EpochBound("the epoch to write is more than one day above the clock")
            return self._entry(want, epoch, 1, stamp)
        if recovering or self._below_own_last(set_id, entry):
            last = self._last.get(set_id)
            # Highest reported + 1; a node that reports nothing falls back to this leader's own last write.
            basis = top.epoch if top is not None else (last.epoch if last is not None else entry.epoch)
            epoch = basis + 1
            if epoch > self._epoch_limit():
                raise EpochBound("the epoch to write is more than one day above the clock")
            return self._entry(want, epoch, 1, stamp)
        same = (entry.content_sha256, entry.secrets_sha256, entry.lease_seconds) == (want.content_sha256, want.secrets_sha256, want.lease_seconds)
        if same and entry.retired_at is None:
            return None
        generation = entry.generation if same else entry.generation + 1
        return self._entry(want, entry.epoch, generation, stamp)

    def _epoch_limit(self) -> int:
        """The highest epoch the ledger writes or remembers: a day above the clock, and never above the node's cap."""
        return min(int(self._wall()) + ONE_DAY, MAX_EPOCH)

    def _entry(self, want: Want, epoch: int, generation: int, stamp: str) -> Entry:
        return Entry(
            installation=self._installation,
            cluster_id=self._cluster_id,
            gateway_namespace=want.gateway_namespace,
            gateway_name=want.gateway_name,
            gateway_uid=want.gateway_uid,
            epoch=epoch,
            generation=generation,
            content_sha256=want.content_sha256,
            secrets_sha256=want.secrets_sha256,
            lease_seconds=want.lease_seconds,
            updated_at=stamp,
        )

    def _below_own_last(self, set_id: UUID, entry: Entry) -> bool:
        last = self._last.get(set_id)
        return last is not None and last.ahead_of(replace(entry.revision, sha256=""))

    # -- writing ---------------------------------------------------------------------------------

    async def _ready(self) -> None:
        """The Lease check, and a new read when an earlier read failed after the ledger had been read once, so a
        passing error on the reread does not leave the ledger unusable until a caller happens to `load`. A ledger
        that was never read still raises `LedgerUnavailable` from `_require_leader`."""
        if not self.loaded and self._object is not None and self._may_write():
            await self.load()
        self._require_leader()

    def _require_leader(self) -> None:
        if not self._may_write():
            raise NotLeader("this replica does not hold the Lease")
        if not self.loaded or self._object is None:
            raise LedgerUnavailable("the ledger has not been read")

    async def _write(self, set_id: UUID, entry: Entry | None, *, remove: bool = False) -> bool:
        """One compare-and-swap. True when it was written; False after a conflict, with the ConfigMap re-read
        (the caller decides again, and a re-read entry below this leader's own last write is the second
        recovery trigger)."""
        assert self._object is not None
        candidate = copy.deepcopy(self._object)
        data = candidate.setdefault("data", {})
        if remove or entry is None:
            data.pop(str(set_id), None)
        else:
            data[str(set_id)] = entry.to_json()
        if sum(len(k) + len(v) for k, v in data.items()) > MAX_OBJECT_BYTES:
            raise LedgerFull("the ledger would pass its size limit")
        self._require_leader()  # the Lease is looked at again right before the write
        try:
            stored = await self._api.update(CONFIG_MAPS.at(self._namespace), self._name, candidate)
        except Conflict:
            if self._metrics is not None:
                self._metrics.ledger_cas_conflicts.inc()
            await self._reread_after_conflict(set_id)
            return False
        except (ApiError, ApiUnavailable) as error:
            raise LedgerUnavailable("the ledger could not be written") from error
        self._take(stored)
        if entry is not None and not remove:
            self._last[set_id] = entry.revision
            self._behind.pop(set_id, None)
        return True

    async def _reread_after_conflict(self, set_id: UUID) -> None:
        before = self._last.get(set_id)
        await self.load()
        entry = self._entries.get(set_id)
        if before is not None and (entry is None or before.ahead_of(replace(entry.revision, sha256=""))):
            # The ledger went back: the entry is gone or below what this leader wrote.
            self._behind[set_id] = before
            if self._metrics is not None:
                self._metrics.ledger_behind_nodes.inc(trigger="conflict")
            log("ledger_behind_nodes", level="warn", set_id=set_id, trigger="conflict", epoch=before.epoch, generation=before.generation)

    # -- operator and housekeeping -----------------------------------------------------------------

    async def fence(self, set_id: UUID, epoch: int, gateway: tuple[str, str]) -> Entry:
        """Writes `epoch` with generation 1 and no content hashes, so the next allocation is generation 2 of
        that epoch and every node takes it. Refuses an epoch outside 1..MAX_EPOCH (no node takes more) and one that is
        not above the entry's. The operator tool
        builds a `Ledger` with `may_write=lambda: True` (it has no Lease) and calls `load` first; a running
        leader writes the next allocation on top of it after its next conflict."""
        if not 1 <= epoch <= MAX_EPOCH:
            raise ValueError(f"the epoch must be between 1 and {MAX_EPOCH}")
        async with self._lock:
            for _ in range(MAX_ATTEMPTS):
                await self._ready()
                old = self._entries.get(set_id)
                if old is not None and epoch <= old.epoch:
                    raise ValueError("the epoch must be above the current one")
                entry = Entry(
                    self._installation, self._cluster_id, gateway[0], gateway[1], old.gateway_uid if old else "", epoch, 1, "", "",
                    old.lease_seconds if old else 0, _iso(self._wall()),
                )
                if await self._write(set_id, entry):
                    self._behind.pop(set_id, None)
                    return entry
            raise LedgerUnavailable("the ledger kept changing")

    async def collect(self, live: Iterable[UUID]) -> int:
        """Marks the entries of sets that are gone (`retired_at`) and removes those retired for longer than
        the retention. Returns the number of entries removed.

        Each entry is taken again from the ledger as last read right before it is written: after a write
        conflict the ConfigMap was read again, and an entry that changed since the pass began (an operator's
        `fence`, a GitOps edit) is left for the next pass, never overwritten with the copy the pass began with."""
        keep = set(live)
        removed = 0
        async with self._lock:
            now = self._wall()
            for set_id, seen in sorted(self._entries.items(), key=lambda item: str(item[0])):
                if set_id in keep or seen.installation != self._installation or seen.cluster_id != self._cluster_id:
                    continue  # a set that is served, or an entry that another installation owns, is not touched
                await self._ready()
                entry = self._entries.get(set_id)
                if entry != seen:
                    continue  # it changed or went away since the pass began
                assert entry is not None
                if entry.retired_at is None:
                    if await self._write(set_id, replace(entry, retired_at=_iso(now), updated_at=_iso(now))):
                        log("ledger_entry_retired", set_id=set_id)
                    continue
                retired = _parse_time(entry.retired_at)
                if retired is not None and now - retired >= self._retention:
                    if await self._write(set_id, None, remove=True):
                        self._last.pop(set_id, None)
                        removed += 1
                        log("ledger_entry_removed", set_id=set_id)
        return removed
