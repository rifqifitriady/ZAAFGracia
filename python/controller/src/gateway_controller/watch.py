"""Informers: a list-then-watch loop that keeps a trimmed, bounded store (K1 design section 9).

The loop is the standard one. List with `limit` and `continue`, remember the list's `resourceVersion`,
watch from it with bookmarks and a server timeout, apply events, re-watch from the last version when
the watch ends. What the design adds, and this file tests:

* Every list page is trimmed as it arrives and the raw page is dropped before the next one is
  requested. A relist keeps the trimmed object of the oldest `retain` own objects only and, for the
  next `retain`, just the key and the creation order (that is all the overflow list needs), so it
  holds one page plus at most `retain` trimmed objects, whatever the namespace contains. Objects of
  other controllers are only counted. The informers of one process share `list_slots`, a semaphore
  that lets only a few of them list at the same time, so the sum over namespaces is bounded too.
* 410 Gone (an HTTP status, an ERROR event, or an expired continue token) drops the watch, relists,
  diffs the new list against the store and replaces the store in one step, so a reconcile never sees
  a half-relisted store. Relists are at least `relist_interval` apart. A relist that was asked for
  stays asked for until a list has been installed, however many API errors come in between.
* A disconnect or timeout re-watches from the last version after a backoff of 1 s doubling to 30 s,
  with jitter, reset by a delivered event (or by a watch that ran for `healthy_watch_seconds`). A
  silent watch is cut at the client read deadline (65 s against the server's 55 s).
* After an API failure the store is trusted again only when the server proves the watch is alive and
  continuous (an event or a bookmark arrives) or when a list has replaced the store; a watch that
  ends without either triggers a relist.
* An object of another controller is counted and dropped. Own objects beyond the informer's grant are
  not stored: their keys are kept in `overflow` (up to `retain` of them, the rest are only counted).
  The grant comes from `max_objects(demand)`, which the controller shares between namespaces; a freed
  slot elsewhere shows up as a request for a relist, which promotes the oldest overflowing object.
* A 404 on the list is never "no objects": the informer reports `crd_missing` or
  `crd_version_unsupported` (after asking API discovery) and keeps its store untouched.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from gateway_controller.kube import (
    ApiError,
    ApiUnavailable,
    Forbidden,
    Gone,
    KubeApi,
    NotFound,
    Resource,
)
from gateway_controller.logs import log
from gateway_controller.metrics import ControllerMetrics
from gateway_controller.trim import Trim

MAX_NAME_LENGTH = 253  # the longest object name the API server accepts
MAX_NAMESPACE_LENGTH = 63
Key = tuple[str, str]  # (namespace, name); the namespace of a cluster-scoped object is ""
OnChange = Callable[[Key], None]


@dataclass(frozen=True)
class Timings:
    page_size: int = 100  # full objects: a page is parsed whole, so it is kept small
    metadata_page_size: int = 500  # metadata only (pods)
    watch_timeout_seconds: int = 55
    read_deadline_seconds: float = 65.0
    relist_interval_seconds: float = 5.0
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 30.0
    discovery_interval_seconds: float = 30.0
    healthy_watch_seconds: float = 5.0
    reconnect_floor_seconds: float = 0.1  # the least gap between two watches, even after events (a server that closes every watch)
    jitter: float = 0.2


DEFAULT_TIMINGS = Timings()


class Store:
    """The trimmed objects of one informer, replaced as a whole by a relist."""

    def __init__(self) -> None:
        self.objects: dict[Key, dict[str, Any]] = {}
        self.overflow: dict[Key, str] = {}
        self.overflow_dropped = 0
        self.foreign = 0

    def get(self, key: Key) -> dict[str, Any] | None:
        return self.objects.get(key)

    def keys(self) -> list[Key]:
        return list(self.objects)

    def values(self) -> list[dict[str, Any]]:
        return list(self.objects.values())

    def __len__(self) -> int:
        return len(self.objects)

    @property
    def overflow_count(self) -> int:
        return len(self.overflow) + self.overflow_dropped

    @property
    def demand(self) -> int:
        """Own objects of this informer, stored or not: what it would store if it were granted room."""
        return len(self.objects) + self.overflow_count


@dataclass
class _Listing:
    """What one relist found: the oldest own objects in creation order (the trimmed object only for the
    oldest `retain`, `None` after that), and counts of the rest."""

    version: str = ""
    own: list[tuple[str, Key, dict[str, Any] | None]] = field(default_factory=list)
    own_total: int = 0
    foreign: int = 0


def _key(obj: dict[str, Any]) -> Key | None:
    meta = obj.get("metadata")
    if not isinstance(meta, dict) or not isinstance(meta.get("name"), str):
        return None
    namespace = meta.get("namespace")
    namespace = namespace if isinstance(namespace, str) else ""
    if len(meta["name"]) > MAX_NAME_LENGTH or len(namespace) > MAX_NAMESPACE_LENGTH:
        return None  # no real API server sends these; nothing unbounded goes into a key, a log line or the queue
    return (namespace, meta["name"])


def _same(old: dict[str, Any] | None, new: dict[str, Any] | None) -> bool:
    """Equal apart from `metadata.resourceVersion`, which changes with every write, ours included:
    a change that touches nothing the controller keeps is not a reason to reconcile."""
    if old is None or new is None:
        return old is new
    strip = lambda obj: {**obj, "metadata": {k: v for k, v in obj["metadata"].items() if k != "resourceVersion"}}  # noqa: E731
    return strip(old) == strip(new)


def _order(trimmed: dict[str, Any]) -> str:
    meta = trimmed["metadata"]
    return f"{meta.get('creationTimestamp', '')}/{meta.get('namespace', '')}/{meta['name']}"


class Informer:
    def __init__(
        self,
        *,
        name: str,
        resource: Resource,
        api: KubeApi,
        trim: Trim,
        max_objects: int | Callable[[int], int],
        on_change: OnChange,
        retain: int | None = None,
        on_resize: Callable[[], None] | None = None,
        label_selector: str | None = None,
        metadata_only: bool = False,
        timings: Timings = DEFAULT_TIMINGS,
        metrics: ControllerMetrics | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        group: str | None = None,
        list_slots: asyncio.Semaphore | None = None,
    ) -> None:
        if retain is None and callable(max_objects):
            raise ValueError("an informer with a shared cap needs `retain`, the most it can ever be granted")
        self.name = name
        self.resource = resource
        self.api = api
        self.trim = trim
        self._max_objects = max_objects
        self.retain: int = retain if retain is not None else int(max_objects)  # type: ignore[arg-type]
        self.on_change = on_change
        self.on_resize = on_resize
        self.label_selector = label_selector
        self.metadata_only = metadata_only
        self.timings = timings
        self.metrics = metrics
        self.clock = clock
        self.sleep = sleep
        self.rng = rng or random.Random()
        self.group = group if group is not None else resource.group
        self._list_slots = list_slots
        self.store = Store()
        self.synced = False
        self.ever_synced = False
        self.unsynced_since: float | None = clock()
        self.failure: str | None = None  # crd_missing, crd_version_unsupported, rbac_denied, unauthorized, api_unreachable
        self.resource_version: str | None = None
        self._last_list = float("-inf")
        self._need_list = True  # set at the start, by a request, by 410; cleared only when a list was installed
        self._relist_gen = 0
        self._page_size = timings.metadata_page_size if metadata_only else timings.page_size
        self._inner: asyncio.Task[None] | None = None
        self._backoff = 0
        self.relists = 0

    def grant(self, demand: int) -> int:
        """How many of `demand` own objects this informer may store now."""
        cap = self._max_objects(demand) if callable(self._max_objects) else self._max_objects
        return max(0, min(cap, demand, self.retain))

    # -- state read by the controller ------------------------------------------------------------

    def unsynced_for(self) -> float:
        """Seconds outside `synced`; 0 while synced."""
        return 0.0 if self.synced or self.unsynced_since is None else self.clock() - self.unsynced_since

    @property
    def overflow(self) -> bool:
        return self.store.overflow_count > 0

    def request_relist(self) -> None:
        """Asks for a fresh list (the own-class set changed, or a slot was freed). The request stays
        until a list has been installed; the relist interval still applies."""
        self._relist_gen += 1
        self._need_list = True
        if self._inner is not None and not self._inner.done():
            self._inner.cancel()

    def demote_to(self, grant: int) -> None:
        """Moves the newest stored objects over `grant` to the overflow list, at once and without a
        list (another namespace needs the room)."""
        store = self.store
        if len(store.objects) <= grant:
            return
        ranked = sorted(store.objects, key=lambda key: (_order(store.objects[key]), key))
        for key in ranked[grant:]:
            order = _order(store.objects.pop(key))
            if len(store.overflow) < self.retain:
                store.overflow[key] = order
            else:
                store.overflow_dropped += 1
            self.on_change(key)
        log("store_overflow", level="warn", resource=self.name, count=store.overflow_count)

    # -- loop ------------------------------------------------------------------------------------

    async def run(self) -> None:
        while True:
            try:
                while self._need_list:  # also a request that came in while the last list was running
                    await self._relist()
                self._inner = asyncio.create_task(self._watch_once())
                await self._inner
                if self.failure is not None:  # the watch ended quietly: only a list can prove the store
                    self._need_list = True
                self._restart("timeout")
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
                self._restart("requested")  # request_relist() cut the watch
            except Gone:
                self._restart("gone")
                self._set_synced(False)
                self._need_list = True
            except NotFound:
                await self._crd_state()
                self._need_list = True
            except Forbidden:
                self._fail("rbac_denied", "error")
                await self._backoff_sleep()
                self._need_list = True
            except ApiError as error:
                self._fail("unauthorized" if error.status == 401 else "api_unreachable", "error")
                await self._backoff_sleep()
            except ApiUnavailable as error:
                self._fail("api_unreachable", error.reason if error.reason in ("stall", "unavailable") else "unavailable")
                await self._backoff_sleep()

    def _restart(self, reason: str) -> None:
        if self.metrics is not None:
            self.metrics.watch_restarts.inc(resource=self.name, reason=reason)
        log("watch_restarted", resource=self.name, reason=reason)

    def _fail(self, state: str, reason: str) -> None:
        self.failure = state
        self._set_synced(False)
        self._restart(reason)

    def _set_synced(self, value: bool) -> None:
        if value:
            self.ever_synced = True
        if value and not self.synced:
            self.unsynced_since = None
        elif not value and self.synced:
            self.unsynced_since = self.clock()
        self.synced = value

    async def _backoff_sleep(self) -> None:
        base = min(self.timings.backoff_max_seconds, self.timings.backoff_base_seconds * (2**self._backoff))
        self._backoff += 1
        await self.sleep(base * (1 + self.rng.uniform(-self.timings.jitter, self.timings.jitter)))

    # -- list ------------------------------------------------------------------------------------

    async def _relist(self) -> None:
        wait = self.timings.relist_interval_seconds - (self.clock() - self._last_list)
        if wait > 0:
            await self.sleep(wait)
        generation = self._relist_gen
        if self.synced:
            self._set_synced(False)
        while True:
            try:
                # Only a few informers list at the same time (see `list_slots`). The slot is released
                # before anything else can run, and the listing is installed straight away.
                async with self._list_slots or contextlib.nullcontext():
                    self._last_list = self.clock()
                    listing = await self._list_pages()
            except Gone:  # an expired continue token: start the list again, still rate limited
                await self.sleep(self.timings.relist_interval_seconds)
                continue
            except ApiUnavailable as error:
                if error.reason == "response_too_large" and self._page_size > 1:
                    self._page_size = max(1, self._page_size // 2)  # a page of big objects: ask for fewer
                    log("page_size_reduced", resource=self.name, count=self._page_size)
                    continue
                raise
            break
        if self.relists and self.metrics is not None:
            self.metrics.relists.inc(resource=self.name)
        self.relists += 1
        self._install(listing)
        self.resource_version = listing.version
        self.failure = None
        self._backoff = 0
        self._need_list = self._relist_gen != generation  # asked again while this list was running
        self._set_synced(True)
        log("relist" if self.relists > 1 else "informer_synced", resource=self.name, objects=len(self.store))

    async def _list_pages(self) -> _Listing:
        """Pages through the list, trimming each object as it arrives. Only the oldest `2 x retain` own
        objects are remembered (enough for the store and the overflow keys), and the trimmed object only
        for the oldest `retain` of them, because no informer is ever granted more than `retain`;
        everything else is counted. An entry never moves towards the front as pages arrive, so an
        object whose trimmed form was let go can never be needed again."""
        listing = _Listing()
        token: str | None = None
        keep = 2 * self.retain
        while True:
            page = await self.api.list(
                self.resource, limit=self._page_size, continue_token=token, label_selector=self.label_selector, metadata_only=self.metadata_only
            )
            for item in page.items:
                key = _key(item)
                if key is None:
                    continue
                trimmed = self.trim(item)
                if trimmed is None:
                    listing.foreign += 1
                else:
                    listing.own_total += 1
                    listing.own.append((_order(trimmed), key, trimmed))
            token, listing.version = page.continue_token, page.resource_version
            del page  # the raw page goes before the next one is requested
            listing.own.sort(key=lambda entry: (entry[0], entry[1]))
            del listing.own[keep:]
            for index in range(self.retain, len(listing.own)):
                order, key, _ = listing.own[index]
                listing.own[index] = (order, key, None)
            if token is None:
                return listing

    def _install(self, listing: _Listing) -> None:
        grant = self.grant(listing.own_total)
        fresh = Store()
        fresh.foreign = listing.foreign
        for _, key, trimmed in listing.own[:grant]:
            assert trimmed is not None  # grant <= retain
            fresh.objects[key] = trimmed
        for order, key, _ in listing.own[grant : grant + self.retain]:
            fresh.overflow[key] = order
        fresh.overflow_dropped = listing.own_total - len(fresh.objects) - len(fresh.overflow)
        if fresh.overflow_count:
            log("store_overflow", level="warn", resource=self.name, count=fresh.overflow_count)
        old = self.store
        changed = {k for k in old.objects.keys() | fresh.objects.keys() if not _same(old.objects.get(k), fresh.objects.get(k))}
        changed |= old.overflow.keys() ^ fresh.overflow.keys()
        self.store = fresh
        for key in sorted(changed):
            self.on_change(key)
        self._resized()

    # -- watch -----------------------------------------------------------------------------------

    async def _watch_once(self) -> None:
        assert self.resource_version is not None
        started = self.clock()
        delivered = False
        async for event in self.api.watch(
            self.resource,
            resource_version=self.resource_version,
            timeout_seconds=self.timings.watch_timeout_seconds,
            label_selector=self.label_selector,
            metadata_only=self.metadata_only,
            read_deadline=self.timings.read_deadline_seconds,
        ):
            meta = event.object.get("metadata")
            version = meta.get("resourceVersion") if isinstance(meta, dict) else None
            if isinstance(version, str):
                self.resource_version = version
            delivered = True
            self._backoff = 0
            if self.failure is not None:  # an event or a bookmark proves a live, continuous watch
                self.failure = None
                self._set_synced(True)
            if event.type != "BOOKMARK":
                self._apply(event.type, event.object)
        short = self.clock() - started < self.timings.healthy_watch_seconds
        if not delivered and short:
            await self._backoff_sleep()  # a watch that ends at once is not a healthy one
        else:
            self._backoff = 0
            if short:  # it delivered something but ended at once: never reconnect faster than the floor
                await self.sleep(self.timings.reconnect_floor_seconds * (1 + self.rng.uniform(0, self.timings.jitter)))

    def _apply(self, kind: str, obj: dict[str, Any]) -> None:
        key = _key(obj)
        if key is None:
            return
        store = self.store
        before = (len(store.objects), store.overflow_count)
        self._apply_to(store, kind, key, obj)
        if (len(store.objects), store.overflow_count) != before:
            self._resized()

    def _apply_to(self, store: Store, kind: str, key: Key, obj: dict[str, Any]) -> None:
        trimmed = self.trim(obj)
        if kind == "DELETED":
            if key in store.objects:
                del store.objects[key]
                self.on_change(key)
            elif key in store.overflow:
                del store.overflow[key]
                self.on_change(key)
            elif trimmed is None:
                store.foreign = max(0, store.foreign - 1)
            return
        if trimmed is None:
            if key in store.objects:
                del store.objects[key]
                store.foreign += 1
                self.on_change(key)
            elif key in store.overflow:
                del store.overflow[key]
                store.foreign += 1
                self.on_change(key)
            elif kind == "ADDED":
                store.foreign += 1
            return
        if key in store.objects:
            same = _same(store.objects[key], trimmed)
            store.objects[key] = trimmed
            if not same:
                self.on_change(key)
        elif key in store.overflow:
            pass  # still over the cap; a relist promotes it when a slot frees
        else:
            if kind == "MODIFIED":
                store.foreign = max(0, store.foreign - 1)  # it was another controller's until now
            if len(store.objects) < self.grant(store.demand + 1):
                store.objects[key] = trimmed
            elif len(store.overflow) < self.retain:
                store.overflow[key] = _order(trimmed)
            else:
                store.overflow_dropped += 1
            self.on_change(key)

    def _resized(self) -> None:
        """The store or the overflow changed size. With a shared cap the controller settles every
        informer (this one's growth can take room from another); on its own an informer settles itself."""
        if self.on_resize is not None:
            self.on_resize()
        else:
            self.settle()

    def settle(self) -> None:
        """Fits the store to what this informer may hold now: what no longer fits is demoted at once,
        and room for an overflowing object is a request for a relist (the keys of the overflow list
        carry no object, so promotion needs a list)."""
        store = self.store
        grant = self.grant(store.demand)
        if len(store.objects) > grant:
            self.demote_to(grant)
        elif store.overflow_count and len(store.objects) < grant:
            self.request_relist()

    # -- discovery -------------------------------------------------------------------------------

    async def _crd_state(self) -> None:
        """The list answered 404. Either the CRDs are not installed or `v1` is not served. Never an
        empty list: the store is left as it is and the state is reported."""
        try:
            versions = await self.api.group_versions(self.group)
        except (ApiError, ApiUnavailable):
            versions = None
        state = "crd_missing" if versions is None else "crd_version_unsupported"
        if versions is not None and self.resource.version in versions:
            state = "crd_missing"  # the group serves the version, so this one kind is missing
        self._fail(state, "error")
        await self.sleep(self.timings.discovery_interval_seconds)
