//! The in-memory store (design sections 4.1 and 7.7).
//!
//! 64 shards of `RwLock<HashMap>`, a second-chance (CLOCK) ring per shard and
//! one commit section (a `Mutex`) that guards every change of the totals, so
//! `bytes` and `entries` never exceed their limits at any sampling. Lookups
//! and hits take only a shard read lock. No lock is held across an `.await`,
//! a body copy or a metric call, and freed allocations are dropped after the
//! section is released.

use std::any::Any;
use std::collections::{HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError, RwLock};

use async_trait::async_trait;
use bytes::Bytes;
use pingora::Result;
use pingora::cache::key::{CacheHashKey, HashBinary};
use pingora::cache::storage::{
    HandleHit, HandleMiss, HitHandler, MissFinishType, MissHandler, PurgeOutcome, PurgeTarget,
    PurgeType, Storage,
};
use pingora::cache::trace::SpanHandle;
use pingora::cache::{CacheKey, CacheMeta};
use pingora::{Error, ErrorType};

use super::NotStored;
use super::key::verifier;

/// Number of shards.
pub(crate) const SHARDS: usize = 64;
/// The most entries one sweep or shrink step removes inside one commit section.
pub(crate) const SWEEP_CHUNK: usize = 256;
/// Smallest capacity a growing fill asks for.
const MIN_FILL_CAPACITY: u64 = 4096;

type Key = HashBinary;

#[cfg(test)]
type CommitObserver = Box<dyn Fn(&ResponseCacheStore) + Send + Sync>;

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The byte and entry caps; every change applies at the next commit or sweep.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Limits {
    pub max_total_bytes: u64,
    pub max_entries: u64,
    pub max_fill_bytes: u64,
    /// What an entry costs besides its head and body (the entry, the map and
    /// ring slots, the allocator's bookkeeping): `ENTRY_OVERHEAD_BYTES`, which
    /// the accounting tests keep within 10 % of the measured heap use.
    pub entry_overhead: u64,
}

/// One route's slice of the store, shared by the snapshots that hold the route
/// and by the entries filled for it.
pub(crate) struct RouteState {
    pub(crate) fingerprint: [u8; 16],
    epoch: AtomicU64,
    max_bytes: AtomicU64,
    bytes: AtomicU64,
    entries: AtomicU64,
    /// Insertion order of this route's entries, always kept so a share set
    /// later (a hot reload) can evict what was committed before it; touched
    /// only inside the commit section and compacted so it never holds many more
    /// slots than the route has entries.
    queue: Mutex<VecDeque<(Key, u64)>>,
    retired: AtomicBool,
}

impl RouteState {
    pub(crate) fn epoch(&self) -> u64 {
        self.epoch.load(Ordering::Acquire)
    }

    pub(crate) fn set_max_bytes(&self, max_bytes: Option<u64>) {
        self.max_bytes
            .store(max_bytes.unwrap_or(0), Ordering::Release);
    }

    pub(crate) fn bytes(&self) -> u64 {
        self.bytes.load(Ordering::Relaxed)
    }

    pub(crate) fn entries(&self) -> u64 {
        self.entries.load(Ordering::Relaxed)
    }

    /// The route's share, `None` when it has none.
    #[cfg(test)]
    pub(crate) fn max_bytes(&self) -> Option<u64> {
        Some(self.max_bytes.load(Ordering::Acquire)).filter(|share| *share != 0)
    }

    /// Marks the route as held by no generation any more; its entries are
    /// swept by the janitor.
    pub(crate) fn retire(&self) {
        self.retired.store(true, Ordering::Release);
    }

    pub(crate) fn is_retired(&self) -> bool {
        self.retired.load(Ordering::Acquire)
    }

    #[cfg(test)]
    fn queue_len(&self) -> usize {
        lock(&self.queue).len()
    }
}

struct Entry {
    key: Key,
    internal: Box<[u8]>,
    header: Box<[u8]>,
    body: Bytes,
    verifier: HashBinary,
    route: Arc<RouteState>,
    route_epoch: u64,
    store_epoch: u64,
    seq: u64,
    recent: AtomicBool,
    /// The serialised metadata's share of `cost`.
    head_cost: u64,
    cost: u64,
}

#[derive(Default)]
struct Commit {
    rings: Vec<VecDeque<(Key, u64)>>,
    cursor: usize,
    seq: u64,
    /// Keys found stale by `sweep_begin`, removed `SWEEP_CHUNK` at a time.
    pending: Vec<Key>,
}

/// Counters for telemetry; all monotonic.
#[derive(Default)]
pub(crate) struct Counters {
    pub evicted_capacity: AtomicU64,
    pub evicted_share: AtomicU64,
    pub evicted_swept: AtomicU64,
    pub commits: AtomicU64,
    pub commit_refused: AtomicU64,
    pub verifier_mismatch: AtomicU64,
    pub purged: AtomicU64,
}

pub(crate) struct ResponseCacheStore {
    shards: Vec<RwLock<HashMap<Key, Arc<Entry>>>>,
    commit: Mutex<Commit>,
    limits: Mutex<Limits>,
    max_total: AtomicU64,
    max_entries: AtomicU64,
    max_fill: AtomicU64,
    overhead: AtomicU64,
    bytes: AtomicU64,
    entries: AtomicU64,
    fill_bytes: AtomicU64,
    fills: AtomicU64,
    epoch: AtomicU64,
    epochs: AtomicU64,
    sweep_requested: AtomicBool,
    pub(crate) counters: Counters,
    /// Called inside the commit section right after a commit added its entry
    /// to the totals, so a test can look at the totals at that instant.
    #[cfg(test)]
    after_commit_changes: Mutex<Option<CommitObserver>>,
}

/// What a flush removed from reach, counted at the time of the epoch change.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Flushed {
    pub entries: u64,
    pub bytes: u64,
}

impl ResponseCacheStore {
    pub(crate) fn new(limits: Limits) -> Self {
        let store = Self {
            shards: (0..SHARDS).map(|_| RwLock::new(HashMap::new())).collect(),
            commit: Mutex::new(Commit {
                rings: (0..SHARDS).map(|_| VecDeque::new()).collect(),
                ..Commit::default()
            }),
            limits: Mutex::new(limits),
            max_total: AtomicU64::new(0),
            max_entries: AtomicU64::new(0),
            max_fill: AtomicU64::new(0),
            overhead: AtomicU64::new(0),
            fills: AtomicU64::new(0),
            bytes: AtomicU64::new(0),
            entries: AtomicU64::new(0),
            fill_bytes: AtomicU64::new(0),
            epoch: AtomicU64::new(1),
            epochs: AtomicU64::new(1),
            sweep_requested: AtomicBool::new(false),
            counters: Counters::default(),
            #[cfg(test)]
            after_commit_changes: Mutex::new(None),
        };
        store.set_limits(limits);
        store
    }

    /// Applies new limits. A raised limit applies at once; a lowered one at
    /// the next commit, and `shrink_step` converges the surplus.
    pub(crate) fn set_limits(&self, limits: Limits) {
        *lock(&self.limits) = limits;
        self.max_total
            .store(limits.max_total_bytes, Ordering::Release);
        self.max_entries
            .store(limits.max_entries, Ordering::Release);
        self.max_fill
            .store(limits.max_fill_bytes, Ordering::Release);
        self.overhead
            .store(limits.entry_overhead, Ordering::Release);
    }

    pub(crate) fn limits(&self) -> Limits {
        *lock(&self.limits)
    }

    pub(crate) fn bytes(&self) -> u64 {
        self.bytes.load(Ordering::Acquire)
    }

    pub(crate) fn entries(&self) -> u64 {
        self.entries.load(Ordering::Acquire)
    }

    /// Fills that hold budget right now.
    pub(crate) fn fills_in_flight(&self) -> u64 {
        self.fills.load(Ordering::Acquire)
    }

    pub(crate) fn fill_bytes(&self) -> u64 {
        self.fill_bytes.load(Ordering::Acquire)
    }

    pub(crate) fn store_epoch(&self) -> u64 {
        self.epoch.load(Ordering::Acquire)
    }

    /// A route epoch no other route state has used.
    fn next_epoch(&self) -> u64 {
        self.epochs.fetch_add(1, Ordering::AcqRel) + 1
    }

    pub(crate) fn new_route(
        &self,
        fingerprint: [u8; 16],
        max_bytes: Option<u64>,
    ) -> Arc<RouteState> {
        Arc::new(RouteState {
            fingerprint,
            epoch: AtomicU64::new(self.next_epoch()),
            max_bytes: AtomicU64::new(max_bytes.unwrap_or(0)),
            bytes: AtomicU64::new(0),
            entries: AtomicU64::new(0),
            queue: Mutex::new(VecDeque::new()),
            retired: AtomicBool::new(false),
        })
    }

    fn shard(&self, key: &Key) -> &RwLock<HashMap<Key, Arc<Entry>>> {
        &self.shards[usize::from(key[0]) % SHARDS]
    }

    fn shard_index(key: &Key) -> usize {
        usize::from(key[0]) % SHARDS
    }

    // ----- fills -----------------------------------------------------------

    /// Reserves `extra` bytes of the fill budget; `false` when it would pass
    /// `max_fill_bytes`.
    fn reserve_fill(&self, extra: u64) -> bool {
        let cap = self.max_fill.load(Ordering::Acquire);
        self.fill_bytes
            .try_update(Ordering::AcqRel, Ordering::Acquire, |used| {
                used.checked_add(extra).filter(|total| *total <= cap)
            })
            .is_ok()
    }

    fn release_fill(&self, bytes: u64) {
        self.fill_bytes.fetch_sub(bytes, Ordering::AcqRel);
    }

    // ----- lookups ---------------------------------------------------------

    fn find(&self, key: &CacheKey) -> Option<Arc<Entry>> {
        let hash = key.combined_bin();
        let entry = self
            .shard(&hash)
            .read()
            .unwrap_or_else(PoisonError::into_inner)
            .get(&hash)
            .cloned()?;
        if entry.verifier != verifier(key.primary_key()) {
            self.counters
                .verifier_mismatch
                .fetch_add(1, Ordering::Relaxed);
            return None;
        }
        entry.recent.store(true, Ordering::Relaxed);
        Some(entry)
    }

    // ----- the commit section ---------------------------------------------

    /// Removes `key` if it still holds the entry with `seq`; returns it.
    fn remove_exact(&self, key: &Key, seq: u64) -> Option<Arc<Entry>> {
        let mut shard = self
            .shard(key)
            .write()
            .unwrap_or_else(PoisonError::into_inner);
        if shard.get(key).is_some_and(|e| e.seq == seq) {
            shard.remove(key)
        } else {
            None
        }
    }

    /// Takes an entry out of the totals. Called only inside the commit section.
    fn account_removed(&self, entry: &Entry) {
        self.bytes.fetch_sub(entry.cost, Ordering::AcqRel);
        self.entries.fetch_sub(1, Ordering::AcqRel);
        entry.route.bytes.fetch_sub(entry.cost, Ordering::AcqRel);
        entry.route.entries.fetch_sub(1, Ordering::AcqRel);
    }

    /// Evicts one entry by second chance; `false` when the store is empty.
    /// Inside the commit section.
    /// `counter` is the eviction reason the removal is counted under.
    fn evict_one(
        &self,
        commit: &mut Commit,
        dropped: &mut Vec<Arc<Entry>>,
        counter: fn(&Counters) -> &AtomicU64,
    ) -> bool {
        let mut budget: usize = commit.rings.iter().map(VecDeque::len).sum::<usize>() * 2 + 8;
        let mut skipped_shards = 0;
        while budget > 0 && skipped_shards < SHARDS {
            let shard = commit.cursor % SHARDS;
            let Some((key, seq)) = commit.rings[shard].pop_front() else {
                commit.cursor = commit.cursor.wrapping_add(1);
                skipped_shards += 1;
                continue;
            };
            budget -= 1;
            let found = self
                .shard(&key)
                .read()
                .unwrap_or_else(PoisonError::into_inner)
                .get(&key)
                .filter(|e| e.seq == seq)
                .cloned();
            let Some(entry) = found else {
                continue; // a stale ring item
            };
            if entry.recent.swap(false, Ordering::Relaxed) {
                commit.rings[shard].push_back((key, seq));
                commit.cursor = commit.cursor.wrapping_add(1);
                skipped_shards = 0;
                continue;
            }
            if let Some(removed) = self.remove_exact(&key, seq) {
                self.account_removed(&removed);
                counter(&self.counters).fetch_add(1, Ordering::Relaxed);
                dropped.push(removed);
                commit.cursor = commit.cursor.wrapping_add(1);
                return true;
            }
        }
        false
    }

    /// Evicts the route's oldest entries until `incoming` fits its share.
    fn make_room_in_route(&self, route: &RouteState, incoming: u64, dropped: &mut Vec<Arc<Entry>>) {
        let share = route.max_bytes.load(Ordering::Acquire);
        if share == 0 {
            return;
        }
        let mut queue = lock(&route.queue);
        while route.bytes.load(Ordering::Acquire) + incoming > share {
            let Some((key, seq)) = queue.pop_front() else {
                break;
            };
            if let Some(removed) = self.remove_exact(&key, seq) {
                self.account_removed(&removed);
                self.counters.evicted_share.fetch_add(1, Ordering::Relaxed);
                dropped.push(removed);
            }
        }
    }

    /// Adds a committed entry to its route's queue and drops the slots of
    /// entries that are gone, so the queue never holds many more slots than the
    /// route has entries. Inside the commit section.
    fn track_in_route(&self, route: &RouteState, key: Key, seq: u64) {
        let mut queue = lock(&route.queue);
        queue.push_back((key, seq));
        let live = usize::try_from(route.entries.load(Ordering::Acquire)).unwrap_or(usize::MAX);
        if queue.len() > live.saturating_mul(2).saturating_add(64) {
            queue.retain(|(key, seq)| {
                self.shard(key)
                    .read()
                    .unwrap_or_else(PoisonError::into_inner)
                    .get(key)
                    .is_some_and(|e| e.seq == *seq)
            });
        }
    }

    /// Inserts `entry`, evicting to fit. Everything that changes the totals
    /// goes through here. `Err` leaves the store unchanged except for what was
    /// already evicted. With `expected_seq` the commit is refused unless the
    /// key still holds the entry with that sequence.
    fn insert(
        &self,
        mut entry: Entry,
        dropped: &mut Vec<Arc<Entry>>,
        expected_seq: Option<u64>,
    ) -> Result<(), NotStored> {
        let mut commit = lock(&self.commit);
        // A route no generation holds any more (a reload changed what it
        // sends or stores) publishes nothing, and a fill that started before
        // a flush finds its key changed.
        if entry.route.is_retired() {
            return Err(NotStored::Fingerprint);
        }
        if entry.route.epoch() != entry.route_epoch || self.store_epoch() != entry.store_epoch {
            return Err(NotStored::Flushed);
        }
        let max_total = self.max_total.load(Ordering::Acquire);
        let max_entries = self.max_entries.load(Ordering::Acquire);
        if entry.cost > max_total || max_entries == 0 {
            return Err(NotStored::StorageError);
        }
        let hash = entry.key;
        // A fill for a key that was filled meanwhile replaces it.
        let existing = self
            .shard(&hash)
            .read()
            .unwrap_or_else(PoisonError::into_inner)
            .get(&hash)
            .map(|e| e.seq);
        // An update of an entry that was replaced or removed since it was read
        // must not undo that.
        if expected_seq.is_some() && existing != expected_seq {
            return Err(NotStored::Flushed);
        }
        if let Some(seq) = existing
            && let Some(removed) = self.remove_exact(&hash, seq)
        {
            self.account_removed(&removed);
            dropped.push(removed);
        }
        self.make_room_in_route(&entry.route, entry.cost, dropped);
        while self.bytes.load(Ordering::Acquire) + entry.cost > max_total
            || self.entries.load(Ordering::Acquire) + 1 > max_entries
        {
            if !self.evict_one(&mut commit, dropped, |c| &c.evicted_capacity) {
                return Err(NotStored::StorageError);
            }
        }
        commit.seq += 1;
        entry.seq = commit.seq;
        let (seq, cost) = (entry.seq, entry.cost);
        let route = Arc::clone(&entry.route);
        self.bytes.fetch_add(cost, Ordering::AcqRel);
        self.entries.fetch_add(1, Ordering::AcqRel);
        route.bytes.fetch_add(cost, Ordering::AcqRel);
        route.entries.fetch_add(1, Ordering::AcqRel);
        #[cfg(test)]
        if let Some(observe) = lock(&self.after_commit_changes).as_ref() {
            observe(self);
        }
        self.shard(&hash)
            .write()
            .unwrap_or_else(PoisonError::into_inner)
            .insert(hash, Arc::new(entry));
        let shard = Self::shard_index(&hash);
        commit.rings[shard].push_back((hash, seq));
        self.track_in_route(&route, hash, seq);
        // Replaced keys leave stale ring items; compact when they pile up.
        let live = self
            .shard(&hash)
            .read()
            .unwrap_or_else(PoisonError::into_inner)
            .len();
        if commit.rings[shard].len() > 2 * live + 64 {
            let map = self
                .shard(&hash)
                .read()
                .unwrap_or_else(PoisonError::into_inner);
            commit.rings[shard].retain(|(k, s)| map.get(k).is_some_and(|e| e.seq == *s));
        }
        self.counters.commits.fetch_add(1, Ordering::Relaxed);
        Ok(())
    }

    // ----- invalidation ----------------------------------------------------

    /// The sequence of the entry a lookup returned `meta` for, when it came
    /// from this store.
    pub(crate) fn entry_version(meta: &CacheMeta) -> Option<u64> {
        meta.extensions().get::<EntryVersion>().map(|v| v.0)
    }

    /// Removes the entry stored under `hash` only if it is still the one with
    /// sequence `seq` (the one a request found stale): an entry committed
    /// meanwhile by a request that recompeted is another one and stays.
    /// Returns whether one was removed.
    pub(crate) fn remove_version(&self, hash: &HashBinary, seq: u64) -> bool {
        let removed = {
            let _commit = lock(&self.commit);
            self.remove_exact(hash, seq).inspect(|entry| {
                self.account_removed(entry);
                self.counters.purged.fetch_add(1, Ordering::Relaxed);
            })
        };
        removed.is_some()
    }

    /// Removes the entry stored under `hash`, whichever it is.
    #[cfg(test)]
    pub(crate) fn remove(&self, hash: &HashBinary) -> bool {
        let seq = self
            .shard(hash)
            .read()
            .unwrap_or_else(PoisonError::into_inner)
            .get(hash)
            .map(|e| e.seq);
        seq.is_some_and(|seq| self.remove_version(hash, seq))
    }

    /// What is reachable now, among the entries `counted` selects. An entry
    /// that an earlier flush already made unreachable and the janitor has not
    /// swept yet is not counted again. Called inside the commit section, so
    /// no commit adds an entry meanwhile.
    fn reachable(&self, counted: impl Fn(&Entry) -> bool) -> Flushed {
        let mut flushed = Flushed {
            entries: 0,
            bytes: 0,
        };
        for shard in &self.shards {
            let map = shard.read().unwrap_or_else(PoisonError::into_inner);
            for entry in map.values() {
                if counted(entry) && !self.is_stale(entry) {
                    flushed.entries += 1;
                    flushed.bytes += entry.cost;
                }
            }
        }
        flushed
    }

    /// Makes every entry of `route` unreachable at once (its epoch moves, so
    /// the key changes) and asks the janitor to sweep. Counts are taken at the
    /// time of the epoch change and cover only entries still reachable, so a
    /// second flush before the sweep reports nothing twice.
    pub(crate) fn flush_route(&self, route: &RouteState) -> Flushed {
        let _commit = lock(&self.commit);
        let flushed = self.reachable(|e| std::ptr::eq(&*e.route, route));
        route.epoch.store(self.next_epoch(), Ordering::Release);
        self.sweep_requested.store(true, Ordering::Release);
        flushed
    }

    /// The same for the whole store.
    pub(crate) fn flush_all(&self) -> Flushed {
        let _commit = lock(&self.commit);
        let flushed = self.reachable(|_| true);
        self.epoch.store(self.next_epoch(), Ordering::Release);
        self.sweep_requested.store(true, Ordering::Release);
        flushed
    }

    /// Asks for a sweep, for example after a route was retired.
    pub(crate) fn request_sweep(&self) {
        self.sweep_requested.store(true, Ordering::Release);
    }

    pub(crate) fn sweep_pending(&self) -> bool {
        self.sweep_requested.load(Ordering::Acquire) || !lock(&self.commit).pending.is_empty()
    }

    fn is_stale(&self, entry: &Entry) -> bool {
        entry.route.retired.load(Ordering::Acquire)
            || entry.route.epoch() != entry.route_epoch
            || self.store_epoch() != entry.store_epoch
    }

    /// Collects the keys of every unreachable entry. Takes shard read locks
    /// one at a time and never the commit section for longer than the swap.
    pub(crate) fn sweep_begin(&self) {
        self.sweep_requested.store(false, Ordering::Release);
        let mut found = Vec::new();
        for shard in &self.shards {
            let map = shard.read().unwrap_or_else(PoisonError::into_inner);
            found.extend(
                map.iter()
                    .filter(|(_, e)| self.is_stale(e))
                    .map(|(k, _)| *k),
            );
        }
        lock(&self.commit).pending.extend(found);
    }

    /// Removes at most `SWEEP_CHUNK` unreachable entries; returns how many.
    pub(crate) fn sweep_step(&self) -> usize {
        let mut dropped = Vec::new();
        {
            let mut commit = lock(&self.commit);
            let take = commit.pending.len().min(SWEEP_CHUNK);
            let start = commit.pending.len() - take;
            let keys: Vec<Key> = commit.pending.drain(start..).collect();
            for key in keys {
                let stale = self
                    .shard(&key)
                    .read()
                    .unwrap_or_else(PoisonError::into_inner)
                    .get(&key)
                    .filter(|e| self.is_stale(e))
                    .map(|e| e.seq);
                if let Some(seq) = stale
                    && let Some(removed) = self.remove_exact(&key, seq)
                {
                    self.account_removed(&removed);
                    self.counters.evicted_swept.fetch_add(1, Ordering::Relaxed);
                    dropped.push(removed);
                }
            }
        }
        dropped.len()
    }

    /// After a limit was lowered: evicts up to `SWEEP_CHUNK` entries while the
    /// totals are over. Returns how many were removed.
    pub(crate) fn shrink_step(&self) -> usize {
        let mut dropped = Vec::new();
        {
            let mut commit = lock(&self.commit);
            let max_total = self.max_total.load(Ordering::Acquire);
            let max_entries = self.max_entries.load(Ordering::Acquire);
            while dropped.len() < SWEEP_CHUNK
                && (self.bytes() > max_total || self.entries() > max_entries)
            {
                if !self.evict_one(&mut commit, &mut dropped, |c| &c.evicted_swept) {
                    break;
                }
            }
        }
        dropped.len()
    }

    pub(crate) fn over_limits(&self) -> bool {
        self.bytes() > self.max_total.load(Ordering::Acquire)
            || self.entries() > self.max_entries.load(Ordering::Acquire)
    }
}

// ---------------------------------------------------------------------------
// Fills

/// What a fill needs to know, carried from the request to the storage in the
/// key's extensions.
#[derive(Clone)]
pub(crate) struct FillFacts {
    pub route: Arc<RouteState>,
    pub route_epoch: u64,
    pub store_epoch: u64,
    pub account: Arc<FillAccount>,
}

/// The bytes one fill holds of the store's fill budget, charged by capacity
/// (design section 7.7). The request hook charges each upstream chunk before
/// the storage sees it, so an oversized or over-budget fill is abandoned in a
/// way that releases the waiters together; the miss handler only appends into
/// the capacity that was charged.
pub(crate) struct FillAccount {
    store: &'static ResponseCacheStore,
    max_body: u64,
    len: AtomicU64,
    cap: AtomicU64,
    /// `u64::MAX` while the response has no `Content-Length`.
    expected: AtomicU64,
    refusal: Mutex<Option<NotStored>>,
    /// The account counts in `fills_in_flight`: set when the storage starts a
    /// fill for it, so a request that only looked the key up (a hit, or a
    /// request the predictor sent upstream) is not counted.
    registered: AtomicBool,
}

impl FillAccount {
    pub(crate) fn new(store: &'static ResponseCacheStore, max_body: u64) -> Arc<Self> {
        Arc::new(Self {
            store,
            max_body,
            len: AtomicU64::new(0),
            cap: AtomicU64::new(0),
            expected: AtomicU64::new(u64::MAX),
            refusal: Mutex::new(None),
            registered: AtomicBool::new(false),
        })
    }

    pub(crate) fn store(&self) -> &'static ResponseCacheStore {
        self.store
    }

    /// Counts this account as a fill in progress, once.
    fn register(&self) {
        if !self.registered.swap(true, Ordering::AcqRel) {
            self.store.fills.fetch_add(1, Ordering::AcqRel);
        }
    }

    pub(crate) fn expect_length(&self, length: Option<u64>) {
        self.expected
            .store(length.unwrap_or(u64::MAX), Ordering::Release);
    }

    pub(crate) fn capacity(&self) -> u64 {
        self.cap.load(Ordering::Acquire)
    }

    /// The capacity a fill of `len` bytes needs when it has `cap`.
    pub(crate) fn grown(cap: u64, len: u64, expected: Option<u64>, max_body: u64) -> u64 {
        if cap == 0
            && let Some(expected) = expected
        {
            return expected.max(len).min(max_body.max(len));
        }
        len.max(cap.saturating_mul(2))
            .max(MIN_FILL_CAPACITY)
            .min(max_body.max(len))
    }

    /// Charges one more chunk. `TooLargeStreamed` when the body passes
    /// `max_body_bytes`, `FillBudget` when the budget cannot take the growth.
    pub(crate) fn charge(&self, chunk: usize) -> Result<(), NotStored> {
        let len = self.len.load(Ordering::Acquire) + chunk as u64;
        if len > self.max_body {
            return Err(self.refuse(NotStored::TooLargeStreamed));
        }
        let cap = self.cap.load(Ordering::Acquire);
        if len > cap {
            let expected = self.expected.load(Ordering::Acquire);
            let expected = (expected != u64::MAX).then_some(expected);
            let new_cap = Self::grown(cap, len, expected, self.max_body);
            if !self.store.reserve_fill(new_cap - cap) {
                return Err(self.refuse(NotStored::FillBudget));
            }
            self.cap.store(new_cap, Ordering::Release);
        }
        self.len.store(len, Ordering::Release);
        Ok(())
    }

    fn refuse(&self, reason: NotStored) -> NotStored {
        *lock(&self.refusal) = Some(reason);
        reason
    }

    /// Why this fill was abandoned or refused, when it was.
    pub(crate) fn refusal(&self) -> Option<NotStored> {
        *lock(&self.refusal)
    }
}

impl Drop for FillAccount {
    fn drop(&mut self) {
        self.store.release_fill(self.cap.load(Ordering::Acquire));
        if self.registered.load(Ordering::Acquire) {
            self.store.fills.fetch_sub(1, Ordering::AcqRel);
        }
    }
}

struct Miss {
    store: &'static ResponseCacheStore,
    key: Key,
    verifier: HashBinary,
    internal: Box<[u8]>,
    header: Box<[u8]>,
    facts: FillFacts,
    buf: Vec<u8>,
}

#[async_trait]
impl HandleMiss for Miss {
    async fn write_body(&mut self, data: Bytes, _eof: bool) -> Result<()> {
        let cap = self.facts.account.capacity();
        if (self.buf.len() + data.len()) as u64 > cap {
            // The hook charges every chunk first; reaching here is a bug or a
            // storage used without it.
            self.facts.account.refuse(NotStored::StorageError);
            return Error::e_explain(
                ErrorType::InternalError,
                "fill exceeds its charged capacity",
            );
        }
        if (self.buf.capacity() as u64) < cap {
            self.buf.reserve_exact(cap as usize - self.buf.len());
        }
        self.buf.extend_from_slice(&data);
        Ok(())
    }

    async fn finish(mut self: Box<Self>) -> Result<MissFinishType> {
        let account = Arc::clone(&self.facts.account);
        let expected = account.expected.load(Ordering::Acquire);
        if expected != u64::MAX && self.buf.len() as u64 != expected {
            account.refuse(NotStored::Incomplete);
            return Error::e_explain(ErrorType::InternalError, "body is not complete");
        }
        // Give back the slack: the entry is accounted by capacity. The copy
        // that shrinking may make is charged to the fill budget first; when
        // the budget cannot take it the entry keeps its capacity.
        let len = self.buf.len() as u64;
        if self.buf.capacity() as u64 > len && self.store.reserve_fill(len) {
            self.buf.shrink_to_fit();
            self.store.release_fill(len);
        }
        let head_cost = (self.internal.len() + self.header.len()) as u64;
        let overhead = self.store.overhead.load(Ordering::Acquire);
        let cost = head_cost + self.buf.capacity() as u64 + overhead;
        let body = Bytes::from(std::mem::take(&mut self.buf));
        let size = body.len();
        let entry = Entry {
            key: self.key,
            internal: std::mem::take(&mut self.internal),
            header: std::mem::take(&mut self.header),
            body,
            verifier: self.verifier,
            route: Arc::clone(&self.facts.route),
            route_epoch: self.facts.route_epoch,
            store_epoch: self.facts.store_epoch,
            seq: 0,
            recent: AtomicBool::new(false),
            head_cost,
            cost,
        };
        let mut dropped = Vec::new();
        let result = self.store.insert(entry, &mut dropped, None);
        drop(dropped);
        match result {
            Ok(()) => Ok(MissFinishType::Created(size)),
            Err(reason) => {
                self.store
                    .counters
                    .commit_refused
                    .fetch_add(1, Ordering::Relaxed);
                account.refuse(reason);
                Error::e_explain(ErrorType::InternalError, "entry was not committed")
            }
        }
    }
}

/// The sequence of the entry a `CacheMeta` was read from, carried in the
/// meta's extensions from the lookup to `update_meta`.
#[derive(Clone, Copy)]
struct EntryVersion(u64);

struct Hit {
    body: Option<Bytes>,
}

#[async_trait]
impl HandleHit for Hit {
    async fn read_body(&mut self) -> Result<Option<Bytes>> {
        Ok(self.body.take())
    }

    async fn finish(
        self: Box<Self>,
        _storage: &'static (dyn Storage + Sync),
        _key: &CacheKey,
        _trace: &SpanHandle,
    ) -> Result<()> {
        Ok(())
    }

    fn as_any(&self) -> &(dyn Any + Send + Sync) {
        self
    }

    fn as_any_mut(&mut self) -> &mut (dyn Any + Send + Sync) {
        self
    }
}

#[async_trait]
impl Storage for ResponseCacheStore {
    async fn lookup(
        &'static self,
        key: &CacheKey,
        _trace: &SpanHandle,
    ) -> Result<Option<(CacheMeta, HitHandler)>> {
        let Some(entry) = self.find(key) else {
            return Ok(None);
        };
        match CacheMeta::deserialize(&entry.internal, &entry.header) {
            Ok(mut meta) => {
                // Pingora hands this meta (its extensions included) back to
                // `update_meta`, which uses it to see what the head belongs to.
                meta.extensions_mut().insert(EntryVersion(entry.seq));
                let hit: HitHandler = Box::new(Hit {
                    body: Some(entry.body.clone()),
                });
                Ok(Some((meta, hit)))
            }
            Err(_) => {
                // A head that cannot be read back is never served again.
                let _commit = lock(&self.commit);
                if let Some(removed) = self.remove_exact(&entry.key, entry.seq) {
                    self.account_removed(&removed);
                }
                Ok(None)
            }
        }
    }

    async fn get_miss_handler(
        &'static self,
        key: &CacheKey,
        meta: &CacheMeta,
        _trace: &SpanHandle,
    ) -> Result<MissHandler> {
        let Some(facts) = key.extensions.get::<FillFacts>().cloned() else {
            return Error::e_explain(ErrorType::InternalError, "fill without facts");
        };
        let (internal, header) = meta.serialize()?;
        facts.account.register();
        Ok(Box::new(Miss {
            store: self,
            key: key.combined_bin(),
            verifier: verifier(key.primary_key()),
            internal: internal.into_boxed_slice(),
            header: header.into_boxed_slice(),
            facts,
            buf: Vec::new(),
        }))
    }

    async fn purge(
        &'static self,
        target: PurgeTarget<'_>,
        _purge_type: PurgeType,
        _trace: &SpanHandle,
    ) -> Result<PurgeOutcome> {
        let hash = target.key().combined_bin();
        let mut dropped = Vec::new();
        let outcome = {
            let _commit = lock(&self.commit);
            let seq = self
                .shard(&hash)
                .read()
                .unwrap_or_else(PoisonError::into_inner)
                .get(&hash)
                .map(|e| e.seq);
            match seq.and_then(|seq| self.remove_exact(&hash, seq)) {
                Some(removed) => {
                    self.account_removed(&removed);
                    self.counters.purged.fetch_add(1, Ordering::Relaxed);
                    dropped.push(removed);
                    PurgeOutcome::Purged(None)
                }
                None => PurgeOutcome::NotFound,
            }
        };
        drop(dropped);
        Ok(outcome)
    }

    async fn update_meta(
        &'static self,
        key: &CacheKey,
        meta: &CacheMeta,
        _trace: &SpanHandle,
    ) -> Result<bool> {
        let Some(old) = self.find(key) else {
            return Ok(false);
        };
        // The head was made for the entry that was read at lookup; if the key
        // holds another one now (or the version is unknown) there is nothing
        // to update.
        let read = meta.extensions().get::<EntryVersion>().map(|v| v.0);
        if read != Some(old.seq) {
            return Ok(false);
        }
        self.replace_head(&old, meta)
    }

    fn as_any(&self) -> &(dyn Any + Send + Sync + 'static) {
        self
    }
}

impl ResponseCacheStore {
    /// Gives `old` the head `meta` describes and keeps its body.
    fn replace_head(&self, old: &Arc<Entry>, meta: &CacheMeta) -> Result<bool> {
        let (internal, header) = meta.serialize()?;
        let head_cost = (internal.len() + header.len()) as u64;
        let entry = Entry {
            key: old.key,
            internal: internal.into_boxed_slice(),
            header: header.into_boxed_slice(),
            body: old.body.clone(),
            verifier: old.verifier,
            route: Arc::clone(&old.route),
            route_epoch: old.route_epoch,
            store_epoch: old.store_epoch,
            seq: 0,
            recent: AtomicBool::new(true),
            head_cost,
            cost: old.cost - old.head_cost + head_cost,
        };
        let mut dropped = Vec::new();
        let result = self.insert(entry, &mut dropped, Some(old.seq));
        drop(dropped);
        Ok(result.is_ok())
    }
}

#[cfg(test)]
impl ResponseCacheStore {
    /// Sums the cost of every stored entry and checks it against the totals
    /// and the per-route counters; returns `(bytes, entries)`.
    fn audit(&self) -> (u64, u64) {
        let _commit = lock(&self.commit);
        let mut bytes = 0;
        let mut entries = 0;
        let mut per_route: HashMap<usize, (u64, u64)> = HashMap::new();
        let mut routes: HashMap<usize, Arc<RouteState>> = HashMap::new();
        for shard in &self.shards {
            for entry in shard.read().unwrap().values() {
                bytes += entry.cost;
                entries += 1;
                let id = Arc::as_ptr(&entry.route) as usize;
                let slot = per_route.entry(id).or_default();
                slot.0 += entry.cost;
                slot.1 += 1;
                routes.insert(id, Arc::clone(&entry.route));
            }
        }
        assert_eq!(bytes, self.bytes(), "bytes counter");
        assert_eq!(entries, self.entries(), "entries counter");
        for (id, (route_bytes, route_entries)) in per_route {
            assert_eq!(route_bytes, routes[&id].bytes(), "route bytes");
            assert_eq!(route_entries, routes[&id].entries(), "route entries");
        }
        (bytes, entries)
    }
}

#[cfg(test)]
mod tests {
    use std::time::{Duration, SystemTime};

    use pingora::cache::trace::Span;
    use pingora::http::ResponseHeader;

    use gateway_config::ENTRY_OVERHEAD_BYTES;

    use super::super::key::{KeyParts, frame};
    use super::*;

    const OVERHEAD: u64 = 512;

    fn limits(total: u64, entries: u64) -> Limits {
        Limits {
            max_total_bytes: total,
            max_entries: entries,
            max_fill_bytes: 50_000,
            entry_overhead: OVERHEAD,
        }
    }

    fn leak(limits: Limits) -> &'static ResponseCacheStore {
        Box::leak(Box::new(ResponseCacheStore::new(limits)))
    }

    fn span() -> SpanHandle {
        Span::inactive().handle()
    }

    fn meta(fresh: u64) -> CacheMeta {
        let now = SystemTime::now();
        let mut head = ResponseHeader::build(200, None).unwrap();
        head.append_header("content-type", "text/plain").unwrap();
        CacheMeta::new(now + Duration::from_secs(fresh), now, 0, 0, head)
    }

    fn lookup_key(store: &ResponseCacheStore, route: &RouteState, target: &str) -> CacheKey {
        CacheKey::new(
            frame(&KeyParts {
                fingerprint: route.fingerprint,
                route_epoch: route.epoch(),
                store_epoch: store.store_epoch(),
                host: "h",
                target,
                accept_encoding: 0,
                vary: &[],
                partition: &[0],
            })
            .expect("the test key fields are short"),
            "",
        )
    }

    fn fill_key(
        store: &'static ResponseCacheStore,
        route: &Arc<RouteState>,
        target: &str,
        account: &Arc<FillAccount>,
    ) -> CacheKey {
        let mut key = lookup_key(store, route, target);
        key.extensions.insert(FillFacts {
            route: Arc::clone(route),
            route_epoch: route.epoch(),
            store_epoch: store.store_epoch(),
            account: Arc::clone(account),
        });
        key
    }

    /// One whole fill, as the request path does it.
    async fn fill(
        store: &'static ResponseCacheStore,
        route: &Arc<RouteState>,
        target: &str,
        body: &[u8],
    ) -> std::result::Result<(), Option<NotStored>> {
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(body.len() as u64));
        account.charge(body.len()).map_err(Some)?;
        let key = fill_key(store, route, target, &account);
        let mut miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        miss.write_body(Bytes::copy_from_slice(body), true)
            .await
            .unwrap();
        match miss.finish().await {
            Ok(_) => Ok(()),
            Err(_) => Err(account.refusal()),
        }
    }

    async fn hit(
        store: &'static ResponseCacheStore,
        route: &Arc<RouteState>,
        target: &str,
    ) -> Option<Bytes> {
        let key = lookup_key(store, route, target);
        let (_meta, mut handler) = store.lookup(&key, &span()).await.unwrap()?;
        handler.read_body().await.unwrap()
    }

    #[tokio::test]
    async fn a_filled_entry_is_a_hit_with_the_same_bytes_and_is_accounted() {
        let store = leak(limits(100_000, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"hello").await.unwrap();
        assert_eq!(
            hit(store, &route, "/a").await.unwrap(),
            Bytes::from_static(b"hello")
        );
        assert!(hit(store, &route, "/b").await.is_none());
        let (bytes, entries) = store.audit();
        assert_eq!(entries, 1);
        assert!(bytes >= OVERHEAD + 5);
        assert_eq!(route.entries(), 1);
        assert_eq!(store.fill_bytes(), 0, "the fill budget is back to zero");
    }

    #[tokio::test]
    async fn a_verifier_mismatch_is_a_miss_and_is_counted() {
        let store = leak(limits(100_000, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"x").await.unwrap();
        // Two different keys with the same 128-bit hash.
        let mut forged = lookup_key(store, &route, "/other");
        forged.set_primary_bin_override(lookup_key(store, &route, "/a").combined_bin());
        assert!(store.lookup(&forged, &span()).await.unwrap().is_none());
        assert_eq!(store.counters.verifier_mismatch.load(Ordering::Relaxed), 1);
        assert!(hit(store, &route, "/a").await.is_some());
    }

    #[tokio::test]
    async fn a_fill_that_is_not_complete_is_not_stored() {
        let store = leak(limits(100_000, 100));
        let route = store.new_route([1; 16], None);
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(10));
        account.charge(4).unwrap();
        let key = fill_key(store, &route, "/a", &account);
        let mut miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        miss.write_body(Bytes::from_static(b"1234"), true)
            .await
            .unwrap();
        assert!(miss.finish().await.is_err());
        assert_eq!(account.refusal(), Some(NotStored::Incomplete));
        assert_eq!(store.audit(), (0, 0));
        // The key carries a clone of the account, as the session's key does.
        assert_eq!(store.fill_bytes(), 10, "held while the request is alive");
        drop(key);
        drop(account);
        assert_eq!(store.fill_bytes(), 0);
    }

    #[tokio::test]
    async fn a_miss_handler_refuses_bytes_the_hook_did_not_charge() {
        let store = leak(limits(100_000, 100));
        let route = store.new_route([1; 16], None);
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(4));
        account.charge(4).unwrap();
        let key = fill_key(store, &route, "/a", &account);
        let mut miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        assert!(
            miss.write_body(Bytes::from_static(b"12345"), true)
                .await
                .is_err()
        );
        assert_eq!(account.refusal(), Some(NotStored::StorageError));
    }

    #[test]
    fn the_fill_budget_is_charged_by_capacity_and_given_back() {
        let store = leak(Limits {
            max_fill_bytes: 10_000,
            ..limits(1 << 20, 100)
        });
        let a = FillAccount::new(store, 1 << 20);
        a.charge(10).unwrap();
        assert_eq!(
            a.capacity(),
            4096,
            "a small chunk still holds a minimum buffer"
        );
        a.charge(5000).unwrap();
        assert_eq!(a.capacity(), 8192);
        assert_eq!(store.fill_bytes(), 8192);
        let b = FillAccount::new(store, 1 << 20);
        assert_eq!(
            b.charge(4000),
            Err(NotStored::FillBudget),
            "4096 more would pass 10000"
        );
        assert_eq!(b.refusal(), Some(NotStored::FillBudget));
        assert_eq!(store.fill_bytes(), 8192, "a refused charge holds nothing");
        drop(a);
        assert_eq!(store.fill_bytes(), 0);
        b.charge(4000).unwrap();
        drop(b);
        assert_eq!(store.fill_bytes(), 0);
    }

    #[test]
    fn a_known_length_is_reserved_exactly_and_a_streamed_body_is_capped() {
        let store = leak(limits(1 << 20, 100));
        let known = FillAccount::new(store, 10_000);
        known.expect_length(Some(1_000));
        known.charge(100).unwrap();
        assert_eq!(known.capacity(), 1_000);
        let streamed = FillAccount::new(store, 10_000);
        streamed.charge(6_000).unwrap();
        assert_eq!(streamed.capacity(), 6_000);
        streamed.charge(1_000).unwrap();
        assert_eq!(
            streamed.capacity(),
            10_000,
            "doubling never passes max_body_bytes"
        );
        assert_eq!(streamed.charge(3_001), Err(NotStored::TooLargeStreamed));
        assert_eq!(streamed.refusal(), Some(NotStored::TooLargeStreamed));
        assert_eq!(FillAccount::grown(0, 10, None, 1 << 20), 4096);
        assert_eq!(FillAccount::grown(4096, 5000, None, 1 << 20), 8192);
        assert_eq!(FillAccount::grown(0, 10, Some(7), 1 << 20), 10);
    }

    #[test]
    fn a_declared_length_never_reserves_more_than_max_body_bytes() {
        assert_eq!(FillAccount::grown(0, 10, Some(1 << 33), 10_000), 10_000);
        assert_eq!(
            FillAccount::grown(0, 20_000, Some(5), 10_000),
            20_000,
            "bytes already received are never cut"
        );
        let store = leak(Limits {
            max_fill_bytes: 1 << 40,
            ..limits(1 << 20, 100)
        });
        let account = FillAccount::new(store, 10_000);
        account.expect_length(Some(1 << 33));
        account.charge(100).unwrap();
        assert_eq!(account.capacity(), 10_000);
        assert_eq!(store.fill_bytes(), 10_000);
    }

    #[tokio::test]
    async fn totals_never_pass_the_limits_whatever_is_committed() {
        let store = leak(limits(20_000, 12));
        let routes: Vec<_> = (0..3u8).map(|i| store.new_route([i; 16], None)).collect();
        let mut seed = 0x2545_F491_4F6C_DD1Du64;
        let mut next = move || {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            seed
        };
        for round in 0..400 {
            let route = &routes[(next() % 3) as usize];
            let size = (next() % 3000) as usize;
            let target = format!("/{}", next() % 40);
            let body = vec![7u8; size];
            let _ = fill(store, route, &target, &body).await;
            if round % 7 == 0 {
                let _ = hit(store, route, &target).await;
            }
            let (bytes, entries) = store.audit();
            assert!(bytes <= 20_000, "bytes {bytes} after round {round}");
            assert!(entries <= 12, "entries {entries} after round {round}");
        }
        assert!(store.counters.evicted_capacity.load(Ordering::Relaxed) > 0);
    }

    #[tokio::test]
    async fn entries_that_were_hit_outlive_entries_nobody_asked_for() {
        // The rings are per shard, so the order of eviction depends on where
        // the keys fall; what second chance promises is a strong preference.
        let store = leak(limits(1 << 22, 200));
        let route = store.new_route([1; 16], None);
        for i in 0..200 {
            fill(store, &route, &format!("/old/{i}"), b"x")
                .await
                .unwrap();
        }
        for i in 0..100 {
            assert!(hit(store, &route, &format!("/old/{i}")).await.is_some());
        }
        for i in 0..100 {
            fill(store, &route, &format!("/new/{i}"), b"x")
                .await
                .unwrap();
        }
        let mut touched = 0;
        let mut untouched = 0;
        for i in 0..200 {
            if hit(store, &route, &format!("/old/{i}")).await.is_some() {
                if i < 100 {
                    touched += 1;
                } else {
                    untouched += 1;
                }
            }
        }
        println!("touched survivors {touched}, untouched survivors {untouched}");
        assert!(touched >= 70, "touched survivors: {touched}");
        assert!(untouched <= 40, "untouched survivors: {untouched}");
        store.audit();
    }

    #[tokio::test]
    async fn a_route_share_evicts_the_routes_own_oldest_first() {
        let store = leak(limits(1 << 20, 1000));
        let small = store.new_route([1; 16], Some(3 * (OVERHEAD + 600)));
        let other = store.new_route([2; 16], None);
        fill(store, &other, "/o1", &[1; 100]).await.unwrap();
        fill(store, &other, "/o2", &[1; 100]).await.unwrap();
        for i in 0..6 {
            fill(store, &small, &format!("/s{i}"), &[2; 100])
                .await
                .unwrap();
        }
        assert!(small.bytes() <= 3 * (OVERHEAD + 600));
        assert!(
            hit(store, &small, "/s0").await.is_none(),
            "oldest of the route is gone"
        );
        assert!(hit(store, &small, "/s5").await.is_some(), "newest is kept");
        assert!(
            hit(store, &other, "/o1").await.is_some(),
            "another route is not touched"
        );
        assert!(hit(store, &other, "/o2").await.is_some());
        assert!(store.counters.evicted_share.load(Ordering::Relaxed) > 0);
        store.audit();
    }

    #[tokio::test]
    async fn a_flush_makes_entries_unreachable_at_once_and_the_sweep_removes_them() {
        let store = leak(limits(1 << 20, 1000));
        let route = store.new_route([1; 16], None);
        let other = store.new_route([2; 16], None);
        fill(store, &route, "/a", b"12345").await.unwrap();
        fill(store, &route, "/b", b"12345").await.unwrap();
        fill(store, &other, "/a", b"12345").await.unwrap();
        let flushed = store.flush_route(&route);
        assert_eq!(flushed.entries, 2);
        assert!(flushed.bytes > 0);
        assert!(
            hit(store, &route, "/a").await.is_none(),
            "the new epoch is a new key"
        );
        assert!(hit(store, &other, "/a").await.is_some());
        assert_eq!(store.entries(), 3, "still counted until swept");
        assert!(store.sweep_pending());
        store.sweep_begin();
        assert_eq!(store.sweep_step(), 2);
        assert_eq!(store.entries(), 1);
        assert!(!store.sweep_pending());
        store.audit();
        let all = store.flush_all();
        assert_eq!(all.entries, 1);
        assert!(hit(store, &other, "/a").await.is_none());
        store.sweep_begin();
        store.sweep_step();
        assert_eq!(store.audit(), (0, 0));
    }

    #[tokio::test]
    async fn a_second_flush_before_the_sweep_counts_only_what_is_still_reachable() {
        let store = leak(limits(1 << 20, 1000));
        let route = store.new_route([1; 16], None);
        let other = store.new_route([2; 16], None);
        for target in ["/a", "/b", "/c"] {
            fill(store, &route, target, b"12345").await.unwrap();
        }
        fill(store, &other, "/a", b"12345").await.unwrap();
        let held = route.bytes();
        let first = store.flush_route(&route);
        assert_eq!((first.entries, first.bytes), (3, held));
        // The janitor has not run: the three entries are still held.
        assert_eq!(store.entries(), 4);
        let second = store.flush_route(&route);
        assert_eq!((second.entries, second.bytes), (0, 0));
        // The whole store counts the other route's entry only.
        let all = store.flush_all();
        assert_eq!(all.entries, 1);
        assert_eq!(store.flush_all().entries, 0);
        // What is filled after the flush is counted by the next one.
        fill(store, &route, "/d", b"12345").await.unwrap();
        let again = store.flush_all();
        assert_eq!(again.entries, 1);
        store.sweep_begin();
        store.sweep_step();
        assert_eq!(store.audit(), (0, 0));
    }

    #[tokio::test]
    async fn a_fill_that_started_before_a_flush_is_refused_at_commit() {
        let store = leak(limits(1 << 20, 1000));
        let route = store.new_route([1; 16], None);
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(3));
        account.charge(3).unwrap();
        let key = fill_key(store, &route, "/a", &account);
        let mut miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        miss.write_body(Bytes::from_static(b"abc"), true)
            .await
            .unwrap();
        store.flush_route(&route);
        assert!(miss.finish().await.is_err());
        assert_eq!(account.refusal(), Some(NotStored::Flushed));
        assert_eq!(store.audit(), (0, 0));
        // The store flush is refused the same way.
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(3));
        account.charge(3).unwrap();
        let key = fill_key(store, &route, "/a", &account);
        let mut miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        miss.write_body(Bytes::from_static(b"abc"), true)
            .await
            .unwrap();
        store.flush_all();
        assert!(miss.finish().await.is_err());
        assert_eq!(account.refusal(), Some(NotStored::Flushed));
        assert_eq!(store.audit(), (0, 0));
    }

    #[tokio::test]
    async fn a_lowered_limit_converges_in_chunks_without_a_commit() {
        let store = leak(limits(1 << 20, 1000));
        let route = store.new_route([1; 16], None);
        for i in 0..600 {
            fill(store, &route, &format!("/{i}"), &[1; 200])
                .await
                .unwrap();
        }
        assert_eq!(store.entries(), 600);
        store.set_limits(limits(1 << 20, 100));
        assert!(store.over_limits());
        let mut steps = 0;
        while store.over_limits() {
            let removed = store.shrink_step();
            assert!(removed > 0 && removed <= SWEEP_CHUNK);
            steps += 1;
        }
        assert_eq!(steps, 2, "600 entries down to 100 in chunks of 256");
        assert_eq!(store.entries(), 100);
        // The surplus is counted as `sweep`, not as a capacity eviction.
        assert_eq!(store.counters.evicted_swept.load(Ordering::Relaxed), 500);
        assert_eq!(store.counters.evicted_capacity.load(Ordering::Relaxed), 0);
        store.audit();
        store.set_limits(limits(10_000, 1000));
        while store.over_limits() {
            store.shrink_step();
        }
        assert!(store.bytes() <= 10_000);
        store.audit();
    }

    #[tokio::test]
    async fn an_entry_larger_than_the_store_is_refused_not_stored() {
        let store = leak(limits(2_000, 100));
        let route = store.new_route([1; 16], None);
        assert_eq!(
            fill(store, &route, "/big", &[1; 3000]).await,
            Err(Some(NotStored::StorageError))
        );
        assert_eq!(store.audit(), (0, 0));
    }

    #[tokio::test]
    async fn update_meta_and_purge_keep_the_totals_exact() {
        let store = leak(limits(1 << 20, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"12345").await.unwrap();
        let (before, _) = store.audit();
        let key = lookup_key(store, &route, "/a");
        let (mut longer, _hit) = store.lookup(&key, &span()).await.unwrap().unwrap();
        longer
            .response_header_mut()
            .append_header("x-extra", "y".repeat(500))
            .unwrap();
        assert!(store.update_meta(&key, &longer, &span()).await.unwrap());
        let (after, entries) = store.audit();
        assert_eq!(entries, 1);
        assert!(after != before);
        let (_meta, mut handler) = store.lookup(&key, &span()).await.unwrap().unwrap();
        assert_eq!(
            handler.read_body().await.unwrap().unwrap(),
            Bytes::from_static(b"12345")
        );
        let missing = lookup_key(store, &route, "/zzz");
        assert!(!store.update_meta(&missing, &longer, &span()).await.unwrap());
        let compact = key.to_compact();
        assert_eq!(
            store
                .purge(
                    PurgeTarget::Active(&compact),
                    PurgeType::Invalidation,
                    &span()
                )
                .await
                .unwrap(),
            PurgeOutcome::Purged(None)
        );
        assert_eq!(store.audit(), (0, 0));
        assert_eq!(
            store
                .purge(
                    PurgeTarget::Active(&compact),
                    PurgeType::Invalidation,
                    &span()
                )
                .await
                .unwrap(),
            PurgeOutcome::NotFound
        );
    }

    // ---- the route queue ----------------------------------------------------

    #[tokio::test]
    async fn the_route_queue_stays_bounded_by_the_routes_live_entries() {
        // Ten entries fit; the shares are never reached, so nothing pops the
        // queue, yet it must not keep a slot for every commit that was evicted.
        let store = leak(limits(1 << 20, 10));
        let shared = store.new_route([1; 16], Some(1 << 30));
        let unshared = store.new_route([2; 16], None);
        for i in 0..2_000 {
            // Each route is compacted by its own commits; the other route's
            // capacity evictions can thin it in between, but never past the
            // store's entry limit.
            for route in [&shared, &unshared] {
                fill(store, route, &format!("/{i}"), b"x").await.unwrap();
                let live = route.entries() as usize;
                assert!(
                    route.queue_len() <= 2 * live + 64,
                    "{} slots for {live} entries after commit {i}",
                    route.queue_len()
                );
            }
            assert!(shared.queue_len() <= 2 * 10 + 64);
            assert!(unshared.queue_len() <= 2 * 10 + 64);
        }
        assert!(
            unshared.queue_len() >= unshared.entries() as usize,
            "a route without a share is tracked too, for a share set later"
        );
        // The same key over and over leaves only superseded slots behind.
        for _ in 0..2_000 {
            fill(store, &shared, "/same", b"x").await.unwrap();
        }
        assert!(shared.queue_len() <= 2 * shared.entries() as usize + 64);
        store.audit();
    }

    #[tokio::test]
    async fn a_share_set_after_entries_exist_brings_the_route_under_it() {
        let store = leak(limits(1 << 20, 1000));
        let route = store.new_route([1; 16], None);
        let other = store.new_route([2; 16], None);
        fill(store, &other, "/o", &[1; 100]).await.unwrap();
        for i in 0..8 {
            fill(store, &route, &format!("/s{i}"), &[2; 100])
                .await
                .unwrap();
        }
        let share = 3 * (OVERHEAD + 600);
        assert!(route.bytes() > share, "the route starts over the share");
        route.set_max_bytes(Some(share));
        fill(store, &route, "/s8", &[2; 100]).await.unwrap();
        assert!(route.bytes() <= share, "{} over {share}", route.bytes());
        assert!(hit(store, &route, "/s0").await.is_none(), "oldest is gone");
        assert!(hit(store, &route, "/s8").await.is_some(), "newest is kept");
        assert!(hit(store, &other, "/o").await.is_some());
        assert!(store.counters.evicted_share.load(Ordering::Relaxed) >= 5);
        store.audit();
        // Without a share the route may grow again.
        route.set_max_bytes(None);
        for i in 0..8 {
            fill(store, &route, &format!("/t{i}"), &[2; 100])
                .await
                .unwrap();
        }
        assert!(route.bytes() > share);
        store.audit();
    }

    // ---- hits ---------------------------------------------------------------

    #[tokio::test]
    async fn a_hit_shares_the_stored_body_and_copies_nothing() {
        let store = leak(limits(100_000, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"hello").await.unwrap();
        let stored = store
            .find(&lookup_key(store, &route, "/a"))
            .unwrap()
            .body
            .as_ptr();
        let first = hit(store, &route, "/a").await.unwrap();
        let second = hit(store, &route, "/a").await.unwrap();
        assert_eq!(first, Bytes::from_static(b"hello"));
        assert_eq!(first.as_ptr(), stored, "the first hit is the stored buffer");
        assert_eq!(second.as_ptr(), stored, "so is every later one");
        drop(first);
        let third = hit(store, &route, "/a").await.unwrap();
        assert_eq!(third.as_ptr(), stored);
    }

    // ---- update_meta --------------------------------------------------------

    #[tokio::test]
    async fn update_meta_does_not_overwrite_a_fill_committed_after_the_lookup() {
        let store = leak(limits(1 << 20, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"old body").await.unwrap();
        let key = lookup_key(store, &route, "/a");
        let (read_earlier, _hit) = store.lookup(&key, &span()).await.unwrap().unwrap();
        // A second writer commits a fresh body for the key.
        fill(store, &route, "/a", b"new body").await.unwrap();
        assert!(
            !store
                .update_meta(&key, &read_earlier, &span())
                .await
                .unwrap(),
            "the head belongs to a body that is gone"
        );
        assert_eq!(
            hit(store, &route, "/a").await.unwrap(),
            Bytes::from_static(b"new body")
        );
        store.audit();
    }

    #[tokio::test]
    async fn update_meta_does_not_bring_back_an_entry_removed_after_the_lookup() {
        let store = leak(limits(1 << 20, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"body").await.unwrap();
        let key = lookup_key(store, &route, "/a");
        let (read_earlier, _hit) = store.lookup(&key, &span()).await.unwrap().unwrap();
        assert!(store.remove(&key.combined_bin()));
        assert!(
            !store
                .update_meta(&key, &read_earlier, &span())
                .await
                .unwrap()
        );
        assert_eq!(store.audit(), (0, 0), "nothing was resurrected");
        // The same after a flush: the entry is unreachable but not yet swept.
        fill(store, &route, "/b", b"body").await.unwrap();
        let key = lookup_key(store, &route, "/b");
        let (read_earlier, _hit) = store.lookup(&key, &span()).await.unwrap().unwrap();
        store.flush_all();
        assert!(
            !store
                .update_meta(&key, &read_earlier, &span())
                .await
                .unwrap()
        );
        store.sweep_begin();
        store.sweep_step();
        assert_eq!(store.audit(), (0, 0));
    }

    #[tokio::test]
    async fn the_commit_of_a_new_head_refuses_an_entry_that_changed_since_it_was_read() {
        // The window between reading the entry and committing its new head.
        let store = leak(limits(1 << 20, 100));
        let route = store.new_route([1; 16], None);
        let newer_head = meta(120);
        fill(store, &route, "/a", b"old body").await.unwrap();
        let key = lookup_key(store, &route, "/a");
        let read = store.find(&key).unwrap();
        fill(store, &route, "/a", b"new body").await.unwrap();
        assert!(!store.replace_head(&read, &newer_head).unwrap());
        assert_eq!(
            hit(store, &route, "/a").await.unwrap(),
            Bytes::from_static(b"new body")
        );
        let read = store.find(&key).unwrap();
        assert!(store.remove(&key.combined_bin()));
        assert!(!store.replace_head(&read, &newer_head).unwrap());
        assert_eq!(store.audit(), (0, 0), "a removed entry stays removed");
        // An entry nobody touched is updated.
        fill(store, &route, "/a", b"body").await.unwrap();
        let read = store.find(&key).unwrap();
        assert!(store.replace_head(&read, &newer_head).unwrap());
        assert_eq!(
            hit(store, &route, "/a").await.unwrap(),
            Bytes::from_static(b"body")
        );
        store.audit();
    }

    #[tokio::test]
    async fn update_meta_without_the_version_read_at_lookup_changes_nothing() {
        let store = leak(limits(1 << 20, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"body").await.unwrap();
        let key = lookup_key(store, &route, "/a");
        let (before, _) = store.audit();
        assert!(!store.update_meta(&key, &meta(60), &span()).await.unwrap());
        assert_eq!(store.audit().0, before);
    }

    // ---- commits and limits -------------------------------------------------

    #[tokio::test]
    async fn only_a_fill_the_storage_started_counts_as_in_flight() {
        let store = leak(limits(1 << 20, 100));
        let route = store.new_route([1; 16], None);
        // A request that built a key and found an entry, or that the predictor
        // sent upstream, holds an account and no fill.
        let account = FillAccount::new(store, 1 << 20);
        assert_eq!(store.fills_in_flight(), 0);
        let key = fill_key(store, &route, "/a", &account);
        assert_eq!(store.fills_in_flight(), 0);
        // The fill starts when the storage hands out its miss handler.
        let miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        assert_eq!(store.fills_in_flight(), 1);
        // A second handler for the same account does not count twice.
        let again = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        assert_eq!(store.fills_in_flight(), 1);
        drop((miss, again));
        assert_eq!(store.fills_in_flight(), 1, "the account is still held");
        drop((key, account));
        assert_eq!(store.fills_in_flight(), 0);
        // An account that never became a fill leaves the count at zero too.
        drop(FillAccount::new(store, 1 << 20));
        assert_eq!(store.fills_in_flight(), 0);
    }

    #[tokio::test]
    async fn a_commit_for_a_retired_route_is_refused() {
        let store = leak(limits(1 << 20, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/kept", b"abc").await.unwrap();
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(3));
        account.charge(3).unwrap();
        let key = fill_key(store, &route, "/a", &account);
        let mut miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        miss.write_body(Bytes::from_static(b"abc"), true)
            .await
            .unwrap();
        route.retire();
        assert!(miss.finish().await.is_err());
        assert_eq!(account.refusal(), Some(NotStored::Fingerprint));
        assert_eq!(store.counters.commit_refused.load(Ordering::Relaxed), 1);
        assert_eq!(store.entries(), 1, "only the earlier entry is held");
        // The janitor sweeps what the route held before it was retired.
        store.request_sweep();
        assert!(store.sweep_pending());
        store.sweep_begin();
        assert_eq!(store.sweep_step(), 1);
        assert_eq!(store.audit(), (0, 0));
        assert_eq!(store.counters.evicted_swept.load(Ordering::Relaxed), 1);
    }

    #[tokio::test]
    async fn remove_takes_one_entry_out_of_the_totals() {
        let store = leak(limits(1 << 20, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"12345").await.unwrap();
        fill(store, &route, "/b", b"12345").await.unwrap();
        let hash = lookup_key(store, &route, "/a").combined_bin();
        assert!(store.remove(&hash));
        assert!(!store.remove(&hash), "nothing is left under the key");
        assert_eq!(store.entries(), 1);
        assert_eq!(route.entries(), 1);
        assert!(hit(store, &route, "/a").await.is_none());
        assert!(hit(store, &route, "/b").await.is_some());
        assert_eq!(store.counters.purged.load(Ordering::Relaxed), 1);
        store.audit();
    }

    #[tokio::test]
    async fn a_stale_removal_by_version_leaves_an_entry_committed_since() {
        let store = leak(limits(1 << 20, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"old").await.unwrap();
        let key = lookup_key(store, &route, "/a");
        let (meta, _) = store.lookup(&key, &span()).await.unwrap().unwrap();
        let read = ResponseCacheStore::entry_version(&meta).unwrap();
        let hash = key.combined_bin();

        // A request that recompeted stored a fresh entry meanwhile.
        fill(store, &route, "/a", b"fresh").await.unwrap();
        assert!(!store.remove_version(&hash, read));
        assert_eq!(
            hit(store, &route, "/a").await.unwrap(),
            Bytes::from_static(b"fresh")
        );
        assert_eq!(store.entries(), 1);
        assert_eq!(store.counters.purged.load(Ordering::Relaxed), 0);

        // The version of the entry that is there removes it.
        let key = lookup_key(store, &route, "/a");
        let (meta, _) = store.lookup(&key, &span()).await.unwrap().unwrap();
        let current = ResponseCacheStore::entry_version(&meta).unwrap();
        assert_ne!(current, read);
        assert!(store.remove_version(&hash, current));
        assert!(hit(store, &route, "/a").await.is_none());
        store.audit();
    }

    #[tokio::test]
    async fn totals_are_within_the_limits_at_the_instant_a_commit_changes_them() {
        // The room is made before the entry is added, so no sampler can ever
        // see the totals above a limit; the hook looks at the exact instant
        // right after the commit added its entry.
        let store = leak(limits(6_000, 5));
        let seen = Arc::new(AtomicU64::new(0));
        *lock(&store.after_commit_changes) = Some(Box::new({
            let seen = Arc::clone(&seen);
            move |store: &ResponseCacheStore| {
                let limits = store.limits();
                assert!(store.bytes() <= limits.max_total_bytes, "bytes over");
                assert!(store.entries() <= limits.max_entries, "entries over");
                seen.fetch_add(1, Ordering::Relaxed);
            }
        }));
        let route = store.new_route([1; 16], Some(3_000));
        let other = store.new_route([2; 16], None);
        for i in 0..60 {
            let _ = fill(store, &route, &format!("/{i}"), &[1; 300]).await;
            let _ = fill(store, &other, &format!("/{i}"), &[1; 900]).await;
        }
        assert!(seen.load(Ordering::Relaxed) >= 60);
        assert!(store.counters.evicted_capacity.load(Ordering::Relaxed) > 0);
        assert!(store.counters.evicted_share.load(Ordering::Relaxed) > 0);
        store.audit();
    }

    // ---- accounting against the real heap ---------------------------------

    /// Counts the live heap bytes of the calling thread, so tests running side
    /// by side do not see each other's allocations. The accounting tests fill
    /// and measure on one thread.
    struct CountingAllocator;

    thread_local! {
        static LIVE: std::cell::Cell<i64> = const { std::cell::Cell::new(0) };
    }

    fn live() -> i64 {
        LIVE.try_with(std::cell::Cell::get).unwrap_or(0)
    }

    fn adjust(delta: i64) {
        let _ = LIVE.try_with(|live| live.set(live.get() + delta));
    }

    // SAFETY: every call is forwarded unchanged to the system allocator; only
    // a thread-local counter is updated around it.
    unsafe impl std::alloc::GlobalAlloc for CountingAllocator {
        unsafe fn alloc(&self, layout: std::alloc::Layout) -> *mut u8 {
            let ptr = unsafe { std::alloc::System.alloc(layout) };
            if !ptr.is_null() {
                adjust(layout.size() as i64);
            }
            ptr
        }

        unsafe fn dealloc(&self, ptr: *mut u8, layout: std::alloc::Layout) {
            unsafe { std::alloc::System.dealloc(ptr, layout) };
            adjust(-(layout.size() as i64));
        }

        unsafe fn realloc(&self, ptr: *mut u8, layout: std::alloc::Layout, new: usize) -> *mut u8 {
            let moved = unsafe { std::alloc::System.realloc(ptr, layout, new) };
            if !moved.is_null() {
                adjust(new as i64 - layout.size() as i64);
            }
            moved
        }
    }

    #[global_allocator]
    static COUNTING: CountingAllocator = CountingAllocator;

    /// What `count` fills of `body` bytes cost: the bytes the store accounts
    /// for them, the heap bytes the thread holds because of them, and the
    /// serialised head each entry carries.
    struct Measured {
        count: i64,
        body: i64,
        accounted: i64,
        heap: i64,
        head: i64,
    }

    impl Measured {
        /// The heap an entry holds besides its body and head.
        fn overhead(&self) -> i64 {
            self.heap / self.count - self.body - self.head
        }

        fn check(&self, what: &str) {
            eprintln!(
                "{what}: accounted {} bytes, heap {} bytes per entry (overhead {}, constant {ENTRY_OVERHEAD_BYTES})",
                self.accounted / self.count,
                self.heap / self.count,
                self.overhead()
            );
            assert!(
                self.accounted >= self.heap,
                "{what}: the store accounts {} bytes for {} bytes of heap",
                self.accounted,
                self.heap
            );
            assert!(
                self.accounted * 100 <= self.heap * 110,
                "{what}: the store accounts {} bytes for {} bytes of heap, more than 10 % above",
                self.accounted,
                self.heap
            );
            assert!(
                self.overhead() <= ENTRY_OVERHEAD_BYTES as i64,
                "{what}: an entry holds {} bytes beyond its body and head, more than ENTRY_OVERHEAD_BYTES",
                self.overhead()
            );
        }
    }

    /// How a body arrives.
    #[derive(Clone, Copy)]
    struct Arrival {
        /// Bytes per piece.
        chunk: usize,
        /// Each piece is a slice of a larger buffer.
        slice: bool,
        /// The response had a `Content-Length`.
        known_length: bool,
    }

    fn whole(chunk: usize) -> Arrival {
        Arrival {
            chunk,
            slice: false,
            known_length: true,
        }
    }

    /// Fills `count` entries of `body` bytes, the body arriving as `arrival` says.
    fn measure(count: usize, body: usize, arrival: Arrival) -> Measured {
        let Arrival {
            chunk,
            slice,
            known_length,
        } = arrival;
        let store = leak(Limits {
            entry_overhead: ENTRY_OVERHEAD_BYTES,
            ..limits(1 << 30, 1_000_000)
        });
        let route = store.new_route([1; 16], None);
        let runtime = tokio::runtime::Builder::new_current_thread()
            .build()
            .unwrap();
        let big = vec![7u8; chunk + 4096];
        let fill_one = |target: String| {
            let (store, route, big) = (store, &route, &big);
            async move {
                let account = FillAccount::new(store, 1 << 20);
                account.expect_length(known_length.then_some(body as u64));
                let key = fill_key(store, route, &target, &account);
                let mut miss = store
                    .get_miss_handler(&key, &meta(60), &span())
                    .await
                    .unwrap();
                let mut sent = 0;
                while sent < body {
                    let n = chunk.min(body - sent);
                    account.charge(n).unwrap();
                    let piece = if slice {
                        Bytes::from(big.clone()).slice(100..100 + n)
                    } else {
                        Bytes::copy_from_slice(&big[..n])
                    };
                    sent += n;
                    miss.write_body(piece, sent == body).await.unwrap();
                }
                miss.finish().await.unwrap();
            }
        };
        // One fill first, so what the process sets up once is not charged to the entries.
        runtime.block_on(fill_one("/warm-up".to_string()));
        let (bytes_before, heap_before) = (store.bytes() as i64, live());
        runtime.block_on(async {
            for i in 0..count {
                fill_one(format!("/entry/{i:08}")).await;
            }
        });
        let (internal, header) = meta(60).serialize().unwrap();
        Measured {
            count: count as i64,
            body: body as i64,
            accounted: store.bytes() as i64 - bytes_before,
            heap: live() - heap_before,
            head: (internal.len() + header.len()) as i64,
        }
    }

    /// The accounted size of an entry is within 10 % of what it holds on the
    /// heap, and never below it. Bodies of 1 KiB and more: a smaller entry is
    /// over-counted, which only makes the bound safer.
    #[test]
    fn test_entry_cost_matches_counting_allocator() {
        for body in [1_000, 20_000] {
            measure(500, body, whole(body)).check(&format!("one chunk of {body}"));
        }
        // No Content-Length: the buffer grows by doubling and is trimmed at commit.
        let streamed = Arrival {
            chunk: 700,
            slice: false,
            known_length: false,
        };
        measure(500, 5_000, streamed).check("streamed, 5,000 bytes");
    }

    #[test]
    fn test_many_small_chunks_are_accounted() {
        // One byte at a time: the buffer is charged by capacity and reserved
        // once, so a body that arrives in many pieces holds no more.
        measure(500, 1_000, whole(1)).check("1,000 chunks of 1 byte");
        measure(500, 4_000, whole(3)).check("1,334 chunks of 3 bytes");
        let streamed = Arrival {
            chunk: 1,
            slice: false,
            known_length: false,
        };
        measure(300, 1_000, streamed).check("streamed, 1,000 chunks of 1 byte");
    }

    #[test]
    fn test_slice_of_large_buffer_is_copied() {
        // The stored body is a copy; it does not keep the larger buffer the
        // upstream's piece was sliced from.
        let sliced = |chunk| Arrival {
            chunk,
            slice: true,
            known_length: true,
        };
        measure(500, 1_000, sliced(100)).check("slices of a larger buffer, 100 bytes");
        measure(200, 20_000, sliced(20_000)).check("slices of a larger buffer, 20,000 bytes");
    }

    #[test]
    fn concurrent_fills_lookups_and_flushes_keep_the_totals_within_the_limits() {
        let store = leak(limits(30_000, 20));
        let routes: Vec<_> = (0..2u8)
            .map(|i| store.new_route([i; 16], Some(15_000)))
            .collect();
        let stop = Arc::new(AtomicBool::new(false));
        let sampler = {
            let stop = Arc::clone(&stop);
            std::thread::spawn(move || {
                let mut worst = (0, 0);
                while !stop.load(Ordering::Acquire) {
                    // Both are read lock-free, as the metrics do.
                    worst.0 = worst.0.max(store.bytes());
                    worst.1 = worst.1.max(store.entries());
                }
                worst
            })
        };
        let workers: Vec<_> = (0..6u64)
            .map(|t| {
                let routes = routes.clone();
                std::thread::spawn(move || {
                    let runtime = tokio::runtime::Builder::new_current_thread()
                        .build()
                        .unwrap();
                    let mut seed = 0x9E37_79B9_7F4A_7C15u64 ^ (t + 1);
                    for i in 0..300 {
                        seed ^= seed << 13;
                        seed ^= seed >> 7;
                        seed ^= seed << 17;
                        let route = &routes[(seed % 2) as usize];
                        let target = format!("/{}", (seed >> 8) % 30);
                        let size = ((seed >> 20) % 2500) as usize;
                        runtime.block_on(async {
                            let _ = fill(store, route, &target, &vec![1u8; size]).await;
                            let _ = hit(store, route, &target).await;
                        });
                        if t == 0 && i % 50 == 0 {
                            store.flush_route(route);
                            store.sweep_begin();
                            store.sweep_step();
                        }
                    }
                })
            })
            .collect();
        for worker in workers {
            worker.join().unwrap();
        }
        stop.store(true, Ordering::Release);
        let (max_bytes, max_entries) = sampler.join().unwrap();
        assert!(max_bytes <= 30_000, "bytes seen: {max_bytes}");
        assert!(max_entries <= 20, "entries seen: {max_entries}");
        store.audit();
        assert_eq!(store.fill_bytes(), 0);
    }
}
