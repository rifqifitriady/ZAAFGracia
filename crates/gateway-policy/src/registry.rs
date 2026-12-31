//! The process-level registry of credential sets (credentials design §5.2).
//!
//! Credential state is the one deliberate exception to "owned by the
//! snapshot": a set changes on its own channel, many times between two
//! configuration generations, so it lives in a handle that generations share.
//! A generation that declares a key set holds the handle in its policy state
//! and drops it with the generation. The registry itself keeps the handles
//! the control-plane channel created, and `collect` releases one that a
//! generation once used and none uses any more. A handle that nothing uses,
//! that holds no set and whose tombstones have all expired is idle: it is
//! left out of the persisted file and is the first to go when the registry
//! is full, so the ids the control plane never reuses cannot fill the
//! registry over a node's life.

use std::collections::{BTreeMap, HashMap};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use arc_swap::ArcSwapOption;
use openssl::memcmp;
use openssl::pkey::{PKey, Private};

use crate::api_key::{self, LookupId, ParsedKey};
use crate::credential_set::{
    ConsumerRecord, Delta, Denied, Digest, FullSet, HASH_BYTES, MatchKind, Nack, SetData, SetKind,
};

/// What survives a restart: the fence and the revocations, nothing else.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Fence {
    pub epoch: u64,
    pub generation: u64,
    pub tombstones: BTreeMap<LookupId, i64>,
    /// Certificate and key hashes a client-certificate set revoked, with the
    /// time they stop mattering at. Empty for an API-key set.
    pub denied: BTreeMap<Denied, i64>,
}

/// What one handle holds in memory.
#[derive(Debug)]
pub struct Held {
    pub epoch: u64,
    pub generation: u64,
    pub digest: Digest,
    pub data: SetData,
    /// Revocations this node remembers that the set no longer lists.
    remembered: HashMap<LookupId, i64>,
    /// Every hash refused in a client-certificate set: the set's own deny
    /// list and those the fence remembers that the set no longer lists.
    denied: HashMap<Denied, i64>,
    /// The entries of a client-certificate set by what they match.
    index: CertIndex,
}

/// Entry ids by match value, one table per kind (spki, uri, dns), so that a
/// request looks values up by reference and builds nothing.
#[derive(Debug, Default)]
struct CertIndex {
    by_value: [HashMap<Box<[u8]>, Vec<LookupId>>; 3],
}

impl CertIndex {
    fn build(data: &SetData) -> Self {
        let mut index = Self::default();
        for entry in data.certs.values() {
            index.by_value[entry.kind.rank() as usize]
                .entry(Box::from(&entry.value[..]))
                .or_default()
                .push(entry.id);
        }
        index
    }

    fn ids(&self, kind: MatchKind, value: &[u8]) -> &[LookupId] {
        let slot = match kind {
            MatchKind::SpkiSha256 => 0,
            MatchKind::SanUri => 1,
            MatchKind::SanDns => 2,
        };
        self.by_value[slot].get(value).map_or(&[], Vec::as_slice)
    }
}

/// A certificate an entry of a set names, and how strongly.
#[derive(Debug, Clone)]
pub struct CertMatch {
    pub consumer: ConsumerRecord,
    /// The strongest kind that matched: the key hash, then the URI, then the
    /// name.
    pub strongest: MatchKind,
}

/// The answer of [`KeySetHandle::check_cert`]: refused by the deny list, or what the
/// entries say.
#[derive(Debug, Clone)]
pub enum CertCheck {
    Revoked,
    Resolved(CertResolution),
}

#[derive(Debug, Clone)]
pub enum CertResolution {
    /// No unexpired entry names the certificate.
    Unmapped,
    /// Entries of two different consumers name it.
    Ambiguous,
    Matched(CertMatch),
}

/// Why a presented key failed. Closed; the client sees one 401 for all.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyFailure {
    Unknown,
    Expired,
    Revoked,
    Resurrected,
}

/// A verified key: the consumer it belongs to and its lookup id.
#[derive(Debug, Clone)]
pub struct Verified {
    pub consumer: ConsumerRecord,
    pub credential_id: Arc<str>,
}

/// Freshness posture of a key set (`spec.credential_sets[]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Posture {
    pub max_stale: Duration,
    pub accept_last_known: bool,
    pub grace: Duration,
}

impl Default for Posture {
    fn default() -> Self {
        Self {
            max_stale: Duration::from_secs(900),
            accept_last_known: false,
            grace: Duration::from_secs(86_400),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Availability {
    /// No set held yet.
    Pending,
    Fresh,
    /// Older than `max_stale`, still accepted under `accept_last_known`.
    StaleAccepted,
    Stale,
}

/// Outcome of an accepted message.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Applied {
    pub epoch: u64,
    pub generation: u64,
    pub entries: usize,
    /// Credentials the set listed as active that this node knows as revoked.
    pub resurrected: usize,
    /// The same digest at the same generation was already held.
    pub unchanged: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HandleStatus {
    pub key_set: String,
    pub epoch: u64,
    pub generation: u64,
    pub entries: usize,
    pub age: Option<Duration>,
}

fn anchor() -> Instant {
    static ANCHOR: OnceLock<Instant> = OnceLock::new();
    *ANCHOR.get_or_init(Instant::now)
}

/// A dummy verifier for the work an unknown id still costs, built once.
fn dummy_key() -> &'static PKey<Private> {
    static DUMMY: OnceLock<PKey<Private>> = OnceLock::new();
    DUMMY.get_or_init(|| api_key::hmac_key(&[0x5a; 32]).expect("a non-empty key"))
}

/// Most key sets one node keeps a handle for. A document names at most 16
/// (spec 10.2); the rest is room for sets the control plane sends before the
/// snapshot that declares them. When the registry is full, a message for a
/// new id takes the place of an idle handle; with none idle it is refused,
/// so a confused or hostile sender cannot grow the registry or the fence
/// file.
pub const MAX_KEY_SETS: usize = 32;

/// The detail of the refusal when the registry is full and nothing in it is
/// idle.
pub const TOO_MANY_KEY_SETS: &str = "the node holds too many key sets";

fn unix_now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_secs() as i64)
}

pub struct KeySetHandle {
    id: String,
    held: ArcSwapOption<Held>,
    /// Serialises the messages applied to this set. It is held across the
    /// `persist` callback, so it is the one lock of a set that may be held
    /// while another lock is taken: the order is always `apply`, then
    /// `persist_gate`, then the registry map, then another set's `fence`.
    /// Nothing takes `apply` while holding any of the others.
    apply: Mutex<()>,
    /// Shared by every set of one registry. Held from just before `persist`
    /// until the new fence is stored, so the fences a persist snapshots are
    /// the latest of every set and the writes land in snapshot order.
    persist_gate: Arc<Mutex<()>>,
    /// The last persisted fence. Locked only for a copy or a store, never
    /// across a call out, so any thread may take it under any other lock.
    fence: Mutex<Fence>,
    /// Nanoseconds since the process anchor, plus one, of the last set,
    /// delta or matching beacon; 0 before any.
    fresh: AtomicU64,
    attached: AtomicBool,
    /// Requests accepted on a set older than `max_stale` (`accept_last_known`).
    stale_accepts: AtomicU64,
    /// Messages answered, `[full ack, full nack, delta ack, delta nack]`.
    answered: [AtomicU64; 4],
}

impl std::fmt::Debug for KeySetHandle {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("KeySetHandle")
            .field("id", &self.id)
            .finish_non_exhaustive()
    }
}

impl KeySetHandle {
    #[cfg(test)]
    fn new(id: &str) -> Self {
        Self::with_gate(id, Arc::default())
    }

    fn with_gate(id: &str, persist_gate: Arc<Mutex<()>>) -> Self {
        Self {
            id: id.to_string(),
            held: ArcSwapOption::empty(),
            apply: Mutex::new(()),
            persist_gate,
            fence: Mutex::new(Fence::default()),
            fresh: AtomicU64::new(0),
            attached: AtomicBool::new(false),
            stale_accepts: AtomicU64::new(0),
            answered: Default::default(),
        }
    }

    /// `[full ack, full nack, delta ack, delta nack]`.
    pub fn answered(&self) -> [u64; 4] {
        std::array::from_fn(|i| self.answered[i].load(Ordering::Relaxed))
    }

    fn count_answer<T>(&self, delta: bool, result: &Result<T, Nack>) {
        let index = usize::from(delta) * 2 + usize::from(result.is_err());
        self.answered[index].fetch_add(1, Ordering::Relaxed);
    }

    pub fn count_stale_accept(&self) {
        self.stale_accepts.fetch_add(1, Ordering::Relaxed);
    }

    pub fn stale_accepts(&self) -> u64 {
        self.stale_accepts.load(Ordering::Relaxed)
    }

    pub fn id(&self) -> &str {
        &self.id
    }

    /// What `Hello.credential_state` reports: held in memory, not the file.
    pub fn held_state(&self) -> Option<(u64, u64)> {
        self.held.load().as_ref().map(|h| (h.epoch, h.generation))
    }

    pub fn fence(&self) -> Fence {
        self.fence.lock().unwrap_or_else(|e| e.into_inner()).clone()
    }

    fn touch(&self, now: Instant) {
        let nanos = now.saturating_duration_since(anchor()).as_nanos() as u64;
        self.fresh.store(nanos.saturating_add(1), Ordering::Release);
    }

    /// A beacon for what is held proves the control plane consulted its
    /// database; one for anything else proves nothing.
    pub fn beacon(&self, epoch: u64, generation: u64, now: Instant) -> bool {
        match self.held.load().as_ref() {
            Some(h) if h.epoch == epoch && h.generation == generation => {
                self.touch(now);
                true
            }
            _ => false,
        }
    }

    pub fn age(&self, now: Instant) -> Option<Duration> {
        let fresh = self.fresh.load(Ordering::Acquire);
        (fresh != 0).then(|| {
            now.saturating_duration_since(anchor())
                .saturating_sub(Duration::from_nanos(fresh - 1))
        })
    }

    pub fn availability(&self, posture: &Posture, now: Instant) -> Availability {
        let Some(age) = self.age(now) else {
            return Availability::Pending;
        };
        if age <= posture.max_stale {
            Availability::Fresh
        } else if posture.accept_last_known && age <= posture.max_stale + posture.grace {
            Availability::StaleAccepted
        } else {
            Availability::Stale
        }
    }

    pub fn status(&self, now: Instant) -> HandleStatus {
        let held = self.held.load();
        HandleStatus {
            key_set: self.id.clone(),
            epoch: held.as_ref().map_or(0, |h| h.epoch),
            generation: held.as_ref().map_or(0, |h| h.generation),
            entries: held.as_ref().map_or(0, |h| entries_of(h)),
            age: self.age(now),
        }
    }

    /// Verifies a key against the live set at `now_unix`. Every failure does
    /// the same work: an HMAC and a constant-time compare.
    pub fn verify(&self, key: &ParsedKey, now_unix: i64) -> Result<Verified, KeyFailure> {
        let held = self.held.load();
        let Some(held) = held.as_ref() else {
            return Err(KeyFailure::Unknown);
        };
        let credential = held.data.credentials.get(&key.lookup_id);
        let verifier = credential.and_then(|c| held.data.keys.get(&c.vk_version));
        let (verifier_key, expected): (&PKey<Private>, [u8; 32]) = match (credential, verifier) {
            (Some(c), Some(v)) => (v.hmac(), c.mac),
            _ => (dummy_key(), [0u8; 32]),
        };
        let computed = api_key::mac_with(verifier_key, &key.lookup_id, key.secret());
        let matches = memcmp::eq(&computed, &expected);
        let Some(credential) = credential.filter(|_| matches && verifier.is_some()) else {
            return Err(self.why_not(held, &key.lookup_id));
        };
        if credential.expires_at <= now_unix {
            return Err(KeyFailure::Expired);
        }
        let Some(consumer) = held.data.consumers.get(&credential.consumer) else {
            return Err(KeyFailure::Unknown);
        };
        Ok(Verified {
            consumer: consumer.clone(),
            credential_id: Arc::from(api_key::lookup_text(&credential.lookup_id)),
        })
    }

    /// What kind of set is held, `None` before the first set.
    pub fn kind(&self) -> Option<SetKind> {
        self.held.load().as_ref().map(|h| h.data.kind)
    }

    /// The entries of a client-certificate set that name a certificate with
    /// this key hash, these URIs and these DNS names, unexpired at `now_unix`.
    /// Entries of one consumer agree; entries of two consumers are
    /// ambiguous. A set that is not a client-certificate set names nothing.
    pub fn resolve_cert(
        &self,
        spki_sha256: &[u8; HASH_BYTES],
        uris: &[String],
        dns: &[String],
        now_unix: i64,
    ) -> CertResolution {
        resolve_in(self.held.load().as_ref(), spki_sha256, uris, dns, now_unix)
    }

    /// Whether the certificate or its key is on the deny list, which is the
    /// set's own and what this node remembers of earlier ones.
    pub fn is_cert_revoked(
        &self,
        cert_sha256: &[u8; HASH_BYTES],
        spki_sha256: &[u8; HASH_BYTES],
        now_unix: i64,
    ) -> bool {
        revoked_in(
            self.held.load().as_ref(),
            cert_sha256,
            spki_sha256,
            now_unix,
        )
    }

    /// The deny list and then the entries, both read from one snapshot of the
    /// set, so a delta that lands between the two reads cannot give an answer
    /// that neither generation gives.
    pub fn check_cert(
        &self,
        cert_sha256: &[u8; HASH_BYTES],
        spki_sha256: &[u8; HASH_BYTES],
        uris: &[String],
        dns: &[String],
        now_unix: i64,
    ) -> CertCheck {
        let held = self.held.load();
        let held = held.as_ref();
        if revoked_in(held, cert_sha256, spki_sha256, now_unix) {
            return CertCheck::Revoked;
        }
        CertCheck::Resolved(resolve_in(held, spki_sha256, uris, dns, now_unix))
    }

    /// Nothing uses this handle and nothing in it still protects anything:
    /// only the registry holds it (no generation declares the set and no
    /// message is being applied to it), it holds no set, and every tombstone
    /// of its fence has expired. Such a handle can be dropped: its id comes
    /// back only from a restored database, and the administrative fence
    /// required after a restore raises the epoch anyway. Called with the
    /// registry map locked, which is the only place the map's `Arc` is
    /// cloned, so the count cannot grow while it is read.
    fn idle(self: &Arc<Self>, now_unix: i64) -> bool {
        Arc::strong_count(self) == 1 && self.held.load().is_none() && {
            let fence = self.fence();
            fence.tombstones.values().all(|until| *until <= now_unix)
                && fence.denied.values().all(|until| *until <= now_unix)
        }
    }

    fn why_not(&self, held: &Held, id: &LookupId) -> KeyFailure {
        if held.data.tombstones.contains_key(id) {
            KeyFailure::Revoked
        } else if held.remembered.contains_key(id) {
            KeyFailure::Resurrected
        } else {
            KeyFailure::Unknown
        }
    }

    /// Loads the fence of a previous run (before any message).
    pub fn restore(&self, fence: Fence) {
        *self.fence.lock().unwrap_or_else(|e| e.into_inner()) = fence;
    }

    /// Applies a full set. `persist` writes the new fence before the set
    /// goes live; it returns false when it could not.
    pub fn apply_full(
        &self,
        full: FullSet,
        persist: &mut dyn FnMut(&Fence) -> bool,
        now: Instant,
    ) -> Result<Applied, Nack> {
        let result = self.apply_full_inner(full, persist, now);
        self.count_answer(false, &result);
        result
    }

    fn apply_full_inner(
        &self,
        full: FullSet,
        persist: &mut dyn FnMut(&Fence) -> bool,
        now: Instant,
    ) -> Result<Applied, Nack> {
        let _apply = self.apply.lock().unwrap_or_else(|e| e.into_inner());
        let fence = self.fence();
        let mut data = full.data;
        data.qualify();
        data.prune(full.issued_at);
        if data.digest() != full.content_sha256 {
            return Err(Nack::SetInvalid("the set does not match its digest"));
        }
        data.validate()?;
        match self.held.load().as_ref() {
            Some(held) => {
                // A key set keeps its kind: a full set of the other kind is
                // not a newer version of it.
                if data.kind != held.data.kind {
                    return Err(Nack::SetInvalid("the kind of the set changed"));
                }
                if full.epoch < held.epoch {
                    return Err(Nack::EpochStale);
                }
                if full.epoch == held.epoch {
                    if full.generation < held.generation {
                        return Err(Nack::GenerationConflict);
                    }
                    if full.generation == held.generation {
                        if full.content_sha256 != held.digest {
                            return Err(Nack::GenerationConflict);
                        }
                        self.touch(now);
                        return Ok(applied(held, 0, true));
                    }
                }
            }
            // Nothing in memory: the fence is the floor, and the generation it
            // names is allowed, because the set it described is gone.
            None => {
                if full.epoch < fence.epoch {
                    return Err(Nack::EpochStale);
                }
                if full.epoch == fence.epoch && full.generation < fence.generation {
                    return Err(Nack::GenerationConflict);
                }
            }
        }
        self.install(
            &fence,
            full.epoch,
            full.generation,
            full.issued_at,
            full.content_sha256,
            data,
            persist,
            now,
        )
    }

    pub fn apply_delta(
        &self,
        delta: Delta,
        persist: &mut dyn FnMut(&Fence) -> bool,
        now: Instant,
    ) -> Result<Applied, Nack> {
        let result = self.apply_delta_inner(delta, persist, now);
        self.count_answer(true, &result);
        result
    }

    fn apply_delta_inner(
        &self,
        delta: Delta,
        persist: &mut dyn FnMut(&Fence) -> bool,
        now: Instant,
    ) -> Result<Applied, Nack> {
        let _apply = self.apply.lock().unwrap_or_else(|e| e.into_inner());
        let fence = self.fence();
        let held = self.held.load();
        let Some(held) = held.as_ref() else {
            return Err(Nack::BaseMismatch);
        };
        if delta.epoch < held.epoch {
            return Err(Nack::EpochStale);
        }
        if delta.epoch > held.epoch {
            return Err(Nack::BaseMismatch);
        }
        if delta.generation <= held.generation {
            if delta.generation == held.generation && delta.result_sha256 == held.digest {
                self.touch(now);
                return Ok(applied(held, 0, true));
            }
            return Err(Nack::GenerationConflict);
        }
        if delta.base_generation != held.generation {
            return Err(Nack::BaseMismatch);
        }
        let data = delta.apply_to(&held.data)?;
        if data.digest() != delta.result_sha256 {
            return Err(Nack::SetInvalid("the result does not match its digest"));
        }
        data.validate()?;
        self.install(
            &fence,
            delta.epoch,
            delta.generation,
            delta.issued_at,
            delta.result_sha256,
            data,
            persist,
            now,
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn install(
        &self,
        fence: &Fence,
        epoch: u64,
        generation: u64,
        issued_at: i64,
        digest: Digest,
        mut data: SetData,
        persist: &mut dyn FnMut(&Fence) -> bool,
        now: Instant,
    ) -> Result<Applied, Nack> {
        let mut next = Fence {
            epoch,
            generation,
            tombstones: fence.tombstones.clone(),
            denied: fence.denied.clone(),
        };
        next.tombstones.retain(|_, until| *until > issued_at);
        next.denied.retain(|_, until| *until > issued_at);
        // A shorter time from the set never shortens what this node
        // remembers: the later of the two stands.
        for (id, until) in &data.tombstones {
            next.tombstones
                .entry(*id)
                .and_modify(|held| *held = (*held).max(*until))
                .or_insert(*until);
        }
        for (hash, until) in &data.denied {
            next.denied
                .entry(*hash)
                .and_modify(|held| *held = (*held).max(*until))
                .or_insert(*until);
        }
        let mut resurrected = 0;
        let mut still_revoked = |id: &LookupId| {
            let revoked = next.tombstones.contains_key(id) && !data.tombstones.contains_key(id);
            resurrected += usize::from(revoked);
            !revoked
        };
        data.credentials.retain(|id, _| still_revoked(id));
        data.certs.retain(|id, _| still_revoked(id));
        // The fence holds at most what a set may hold of its own and as much
        // again that the set no longer lists.
        if next.tombstones.len() + next.denied.len() > 2 * crate::credential_set::MAX_CREDENTIALS {
            return Err(Nack::TooLarge);
        }
        // The gate covers the write and the store of this set's fence: a
        // persist of another set cannot snapshot the old fence of this one
        // and land after it.
        let gate = self.persist_gate.lock().unwrap_or_else(|e| e.into_inner());
        if !persist(&next) {
            return Err(Nack::NotReady);
        }
        let remembered: HashMap<LookupId, i64> = next
            .tombstones
            .iter()
            .filter(|(id, _)| !data.tombstones.contains_key(*id))
            .map(|(id, until)| (*id, *until))
            .collect();
        let held = Held {
            epoch,
            generation,
            digest,
            index: CertIndex::build(&data),
            denied: next.denied.iter().map(|(h, u)| (*h, *u)).collect(),
            data,
            remembered,
        };
        let result = applied(&held, resurrected, false);
        *self.fence.lock().unwrap_or_else(|e| e.into_inner()) = next;
        drop(gate);
        self.held.store(Some(Arc::new(held)));
        self.touch(now);
        Ok(result)
    }
}

fn resolve_in(
    held: Option<&Arc<Held>>,
    spki_sha256: &[u8; HASH_BYTES],
    uris: &[String],
    dns: &[String],
    now_unix: i64,
) -> CertResolution {
    let Some(held) = held.filter(|h| h.data.kind == SetKind::ClientCert) else {
        return CertResolution::Unmapped;
    };
    let probes = std::iter::once((MatchKind::SpkiSha256, &spki_sha256[..]))
        .chain(uris.iter().map(|u| (MatchKind::SanUri, u.as_bytes())))
        .chain(dns.iter().map(|d| (MatchKind::SanDns, d.as_bytes())));
    let mut consumer: Option<&Arc<str>> = None;
    let mut strongest: Option<MatchKind> = None;
    for (kind, value) in probes {
        for id in held.index.ids(kind, value) {
            let Some(entry) = held.data.certs.get(id) else {
                continue;
            };
            if entry.expires_at <= now_unix {
                continue;
            }
            match consumer {
                None => consumer = Some(&entry.consumer),
                Some(first) if *first != entry.consumer => return CertResolution::Ambiguous,
                Some(_) => {}
            }
            if strongest.is_none_or(|s| kind.rank() < s.rank()) {
                strongest = Some(kind);
            }
        }
    }
    match (consumer, strongest) {
        (Some(id), Some(strongest)) => match held.data.consumers.get(id) {
            Some(consumer) => CertResolution::Matched(CertMatch {
                consumer: consumer.clone(),
                strongest,
            }),
            None => CertResolution::Unmapped,
        },
        _ => CertResolution::Unmapped,
    }
}

fn revoked_in(
    held: Option<&Arc<Held>>,
    cert_sha256: &[u8; HASH_BYTES],
    spki_sha256: &[u8; HASH_BYTES],
    now_unix: i64,
) -> bool {
    let Some(held) = held else {
        return false;
    };
    [Denied::cert(*cert_sha256), Denied::spki(*spki_sha256)]
        .iter()
        .any(|hash| held.denied.get(hash).is_some_and(|until| *until > now_unix))
}

fn entries_of(held: &Held) -> usize {
    held.data.credentials.len() + held.data.certs.len()
}

fn applied(held: &Held, resurrected: usize, unchanged: bool) -> Applied {
    Applied {
        epoch: held.epoch,
        generation: held.generation,
        entries: entries_of(held),
        resurrected,
        unchanged,
    }
}

#[derive(Debug, Default)]
pub struct CredentialRegistry {
    sets: Mutex<HashMap<String, Arc<KeySetHandle>>>,
    /// The `persist_gate` of every handle.
    persist_gate: Arc<Mutex<()>>,
    /// Set by `take_full_report`, cleared when `try_channel` gives a new id a place.
    full_reported: AtomicBool,
}

impl CredentialRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    fn handle_inner(&self, id: &str, attach: bool) -> Arc<KeySetHandle> {
        let mut sets = self.sets.lock().unwrap_or_else(|e| e.into_inner());
        let handle = sets.entry(id.to_string()).or_insert_with(|| {
            Arc::new(KeySetHandle::with_gate(id, Arc::clone(&self.persist_gate)))
        });
        if attach {
            handle.attached.store(true, Ordering::Release);
        }
        Arc::clone(handle)
    }

    /// The handle a generation holds for a declared key set.
    pub fn attach(&self, id: &str) -> Arc<KeySetHandle> {
        self.handle_inner(id, true)
    }

    /// The handle the channel writes to.
    pub fn channel(&self, id: &str) -> Arc<KeySetHandle> {
        self.handle_inner(id, false)
    }

    /// `channel` for an id that arrived on the wire: a slug, and a new handle
    /// only while fewer than `MAX_KEY_SETS` exist or one of them is idle,
    /// which then makes room. The check, the eviction and the insert happen
    /// under one lock, so two callers cannot both take the last place.
    pub fn try_channel(&self, id: &str) -> Result<Arc<KeySetHandle>, Nack> {
        if !crate::identity::is_slug(id) {
            return Err(Nack::SetInvalid("the key set id is not a slug"));
        }
        let mut sets = self.sets.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(handle) = sets.get(id) {
            return Ok(Arc::clone(handle));
        }
        if sets.len() >= MAX_KEY_SETS {
            let now_unix = unix_now();
            // The smallest idle id goes, so the choice does not depend on the
            // order of the map.
            let idle = sets
                .iter()
                .filter(|(_, handle)| handle.idle(now_unix))
                .map(|(key, _)| key.clone())
                .min();
            let Some(idle) = idle else {
                return Err(Nack::SetInvalid(TOO_MANY_KEY_SETS));
            };
            sets.remove(&idle);
        }
        let handle = Arc::new(KeySetHandle::with_gate(id, Arc::clone(&self.persist_gate)));
        sets.insert(id.to_string(), Arc::clone(&handle));
        // A new id found a place, so the next time the registry has none is
        // a new occurrence.
        self.full_reported.store(false, Ordering::Release);
        Ok(handle)
    }

    /// Takes the right to report a full registry: true the first time it is
    /// called after the registry last gave a new id a place. A caller that
    /// refused an id for want of a place reports it only when this says so,
    /// so a loop of refused messages reports it once.
    pub fn take_full_report(&self) -> bool {
        !self.full_reported.swap(true, Ordering::AcqRel)
    }

    /// How many key sets have a handle.
    pub fn len(&self) -> usize {
        self.sets.lock().unwrap_or_else(|e| e.into_inner()).len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Every key set held in memory, as `(id, epoch, generation)`.
    pub fn held(&self) -> Vec<(String, u64, u64)> {
        let sets = self.sets.lock().unwrap_or_else(|e| e.into_inner());
        let mut out: Vec<_> = sets
            .values()
            .filter_map(|h| h.held_state().map(|(e, g)| (h.id.clone(), e, g)))
            .collect();
        out.sort();
        out
    }

    pub fn statuses(&self, now: Instant) -> Vec<HandleStatus> {
        let sets = self.sets.lock().unwrap_or_else(|e| e.into_inner());
        let mut out: Vec<_> = sets.values().map(|h| h.status(now)).collect();
        out.sort_by(|a, b| a.key_set.cmp(&b.key_set));
        out
    }

    /// The fence of every key set, with `replacement` standing in for set
    /// `id`. It is called from inside `persist`, with `id`'s apply lock and
    /// the persist gate held (it takes neither). The gate makes the other
    /// sets' last persisted fences the latest ones: no other set is between
    /// its write and its store. They are never locked across a call out, and
    /// no other set's apply lock is taken, so two sets persisting at once
    /// cannot wait for each other. An idle handle is left out: its fence
    /// protects nothing, and keeping it would bring the handle back at every
    /// start.
    pub fn fences_with(&self, id: &str, replacement: &Fence) -> BTreeMap<String, Fence> {
        let sets = self.sets.lock().unwrap_or_else(|e| e.into_inner());
        let unix = unix_now();
        let mut out: BTreeMap<String, Fence> = sets
            .values()
            .filter(|h| h.id != id && !h.idle(unix))
            .map(|h| {
                // A tombstone past its expiry protects nothing: the key it
                // names expired by itself.
                let mut fence = h.fence();
                fence.tombstones.retain(|_, until| *until > unix);
                fence.denied.retain(|_, until| *until > unix);
                (h.id.clone(), fence)
            })
            .filter(|(_, f)| f.generation > 0 || !f.tombstones.is_empty() || !f.denied.is_empty())
            .collect();
        out.insert(id.to_string(), replacement.clone());
        out
    }

    /// Releases the keys of a set that a generation once used and no
    /// generation uses now. The handle stays with its fence: the tombstones
    /// are what keep a restored database from reviving a revoked key if the
    /// set is declared again. Once the set is released, the handle is idle
    /// as soon as its last tombstone expires (at once if it has none): from
    /// then on its fence is no longer persisted, and the handle is dropped
    /// when the registry needs its place. Returns how many sets were
    /// released.
    pub fn collect(&self) -> usize {
        let sets = self.sets.lock().unwrap_or_else(|e| e.into_inner());
        let mut released = 0;
        for handle in sets.values() {
            if handle.attached.load(Ordering::Acquire)
                && Arc::strong_count(handle) == 1
                && handle.held.load().is_some()
            {
                handle.held.store(None);
                handle.fresh.store(0, Ordering::Release);
                handle.attached.store(false, Ordering::Release);
                released += 1;
            }
        }
        released
    }
}

/// The registry of this process.
pub fn credential_registry() -> &'static CredentialRegistry {
    static REGISTRY: OnceLock<CredentialRegistry> = OnceLock::new();
    REGISTRY.get_or_init(CredentialRegistry::new)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api_key::{format_key, parse};
    use crate::credential_set::tests::{consumer, credential, sample};

    fn full(epoch: u64, generation: u64, data: SetData) -> FullSet {
        FullSet {
            epoch,
            generation,
            issued_at: 100,
            content_sha256: {
                let mut d = data.clone();
                d.prune(100);
                d.digest()
            },
            data,
        }
    }

    fn ok(_: &Fence) -> bool {
        true
    }

    /// A set whose first credential verifies with the key `key_for(1)`.
    fn live_set() -> SetData {
        let mut data = sample();
        let mac = api_key::mac(&[7u8; 32], &[1; 10], &[5u8; 32]);
        data.credentials.get_mut(&[1; 10]).unwrap().mac = mac;
        data
    }

    fn key() -> ParsedKey {
        parse(&format_key(&[1; 10], &[5u8; 32])).unwrap()
    }

    #[test]
    fn a_full_set_verifies_and_reports_why_not() {
        let h = KeySetHandle::new("partners");
        let now = Instant::now();
        assert_eq!(h.verify(&key(), 50).unwrap_err(), KeyFailure::Unknown);
        h.apply_full(full(1, 1, live_set()), &mut ok, now).unwrap();
        let verified = h.verify(&key(), 50).unwrap();
        assert_eq!(&*verified.consumer.id, "acme");
        assert_eq!(verified.credential_id.len(), 16);
        assert_eq!(h.verify(&key(), 2_000).unwrap_err(), KeyFailure::Expired);
        let wrong = parse(&format_key(&[1; 10], &[6u8; 32])).unwrap();
        assert_eq!(h.verify(&wrong, 50).unwrap_err(), KeyFailure::Unknown);
        let unknown = parse(&format_key(&[0xEE; 10], &[5u8; 32])).unwrap();
        assert_eq!(h.verify(&unknown, 50).unwrap_err(), KeyFailure::Unknown);
        let revoked = parse(&format_key(&[9; 10], &[5u8; 32])).unwrap();
        assert_eq!(h.verify(&revoked, 50).unwrap_err(), KeyFailure::Revoked);
    }

    fn delta(base: u64, generation: u64, result: &SetData) -> Delta {
        Delta {
            epoch: 1,
            base_generation: base,
            generation,
            issued_at: 100,
            result_sha256: result.digest(),
            ..Delta::default()
        }
    }

    #[test]
    fn fencing_follows_the_table() {
        let h = KeySetHandle::new("k");
        let now = Instant::now();
        h.apply_full(full(2, 5, live_set()), &mut ok, now).unwrap();
        // Same generation, same digest: idempotent. Different digest: conflict.
        let again = h.apply_full(full(2, 5, live_set()), &mut ok, now).unwrap();
        assert!(again.unchanged);
        let mut other = live_set();
        other.consumers.insert(Arc::from("zed"), consumer("zed"));
        assert_eq!(
            h.apply_full(full(2, 5, other.clone()), &mut ok, now)
                .unwrap_err(),
            Nack::GenerationConflict
        );
        assert_eq!(
            h.apply_full(full(2, 4, other.clone()), &mut ok, now)
                .unwrap_err(),
            Nack::GenerationConflict
        );
        assert_eq!(
            h.apply_full(full(1, 9, other.clone()), &mut ok, now)
                .unwrap_err(),
            Nack::EpochStale
        );
        h.apply_full(full(2, 6, other.clone()), &mut ok, now)
            .unwrap();
        assert_eq!(h.held_state(), Some((2, 6)));
        // A higher epoch is accepted as a full set.
        h.apply_full(full(3, 1, other), &mut ok, now).unwrap();
        assert_eq!(h.held_state(), Some((3, 1)));
    }

    #[test]
    fn a_corrupt_set_is_refused_and_the_old_one_stays() {
        let h = KeySetHandle::new("k");
        let now = Instant::now();
        h.apply_full(full(1, 1, live_set()), &mut ok, now).unwrap();
        let mut bad = full(1, 2, live_set());
        bad.content_sha256[0] ^= 1;
        assert!(matches!(
            h.apply_full(bad, &mut ok, now),
            Err(Nack::SetInvalid(_))
        ));
        assert_eq!(h.held_state(), Some((1, 1)));
        assert!(h.verify(&key(), 50).is_ok());
    }

    #[test]
    fn a_delta_applies_only_on_its_base_with_a_matching_digest() {
        let h = KeySetHandle::new("k");
        let now = Instant::now();
        h.apply_full(full(1, 1, live_set()), &mut ok, now).unwrap();
        let mut next = live_set();
        next.credentials
            .insert([4; 10], credential(4, "acme", 2_000));
        let mut d = delta(1, 2, &next);
        d.upsert_credentials = vec![credential(4, "acme", 2_000)];
        // Wrong base.
        let mut wrong = d.clone();
        wrong.base_generation = 0;
        assert_eq!(
            h.apply_delta(wrong, &mut ok, now).unwrap_err(),
            Nack::BaseMismatch
        );
        // Wrong digest.
        let mut corrupt = d.clone();
        corrupt.result_sha256[3] ^= 1;
        assert!(matches!(
            h.apply_delta(corrupt, &mut ok, now),
            Err(Nack::SetInvalid(_))
        ));
        let applied = h.apply_delta(d.clone(), &mut ok, now).unwrap();
        assert_eq!((applied.generation, applied.entries), (2, 4));
        // The same delta again is idempotent; an older one conflicts.
        assert!(h.apply_delta(d, &mut ok, now).unwrap().unchanged);
        assert_eq!(
            h.apply_delta(delta(0, 1, &live_set()), &mut ok, now)
                .unwrap_err(),
            Nack::GenerationConflict
        );
        // A delta from another epoch needs a full set first.
        let mut e = delta(2, 3, &next);
        e.epoch = 2;
        assert_eq!(
            h.apply_delta(e, &mut ok, now).unwrap_err(),
            Nack::BaseMismatch
        );
    }

    #[test]
    fn nothing_held_means_a_delta_needs_a_full_set() {
        let h = KeySetHandle::new("k");
        let d = delta(1, 2, &live_set());
        assert_eq!(
            h.apply_delta(d, &mut ok, Instant::now()).unwrap_err(),
            Nack::BaseMismatch
        );
    }

    #[test]
    fn a_restart_keeps_the_fence_and_the_revocations() {
        let h = KeySetHandle::new("k");
        let now = Instant::now();
        let mut saved = None;
        h.apply_full(
            full(1, 3, live_set()),
            &mut |f: &Fence| {
                saved = Some(f.clone());
                true
            },
            now,
        )
        .unwrap();
        let saved = saved.unwrap();
        assert_eq!((saved.epoch, saved.generation), (1, 3));
        assert_eq!(saved.tombstones.get(&[9; 10]), Some(&3_000));

        // A new process: nothing in memory, the fence restored.
        let fresh = KeySetHandle::new("k");
        fresh.restore(saved);
        assert_eq!(fresh.held_state(), None);
        assert_eq!(
            fresh
                .apply_full(full(1, 2, live_set()), &mut ok, now)
                .unwrap_err(),
            Nack::GenerationConflict,
            "older than the fence"
        );
        fresh
            .apply_full(full(1, 3, live_set()), &mut ok, now)
            .unwrap();

        // A restored database lists a revoked id as active again.
        let mut revived = live_set();
        revived.tombstones.clear();
        revived
            .credentials
            .insert([9; 10], credential(9, "acme", 2_000));
        let applied = fresh.apply_full(full(1, 4, revived), &mut ok, now).unwrap();
        assert_eq!(applied.resurrected, 1);
        let id9 = parse(&format_key(&[9; 10], &[5u8; 32])).unwrap();
        assert_eq!(fresh.verify(&id9, 50).unwrap_err(), KeyFailure::Resurrected);
    }

    #[test]
    fn a_failed_persist_keeps_the_old_state() {
        let h = KeySetHandle::new("k");
        let now = Instant::now();
        h.apply_full(full(1, 1, live_set()), &mut ok, now).unwrap();
        let err = h
            .apply_full(full(1, 2, live_set()), &mut |_: &Fence| false, now)
            .unwrap_err();
        assert_eq!(err, Nack::NotReady);
        assert_eq!(h.held_state(), Some((1, 1)));
        assert_eq!(h.fence().generation, 1);
    }

    #[test]
    fn freshness_follows_the_posture() {
        let h = KeySetHandle::new("k");
        let t0 = Instant::now();
        let posture = Posture::default();
        assert_eq!(h.availability(&posture, t0), Availability::Pending);
        h.apply_full(full(1, 1, live_set()), &mut ok, t0).unwrap();
        assert_eq!(h.availability(&posture, t0), Availability::Fresh);
        let late = t0 + Duration::from_secs(901);
        assert_eq!(h.availability(&posture, late), Availability::Stale);
        let lenient = Posture {
            accept_last_known: true,
            grace: Duration::from_secs(100),
            ..posture
        };
        assert_eq!(h.availability(&lenient, late), Availability::StaleAccepted);
        let later = t0 + Duration::from_secs(1_001);
        assert_eq!(h.availability(&lenient, later), Availability::Stale);
        // A beacon for what is held renews; one for anything else does not.
        assert!(!h.beacon(1, 2, later));
        assert!(h.beacon(1, 1, later));
        assert_eq!(h.availability(&posture, later), Availability::Fresh);
    }

    #[test]
    fn collect_releases_only_what_a_generation_used_and_dropped() {
        let registry = CredentialRegistry::new();
        let channel_only = registry.channel("early");
        let used = registry.attach("used");
        assert_eq!(registry.collect(), 0);
        let t = Instant::now();
        used.apply_full(
            FullSet {
                epoch: 1,
                generation: 4,
                issued_at: 1_000,
                data: SetData::default(),
                content_sha256: SetData::default().digest(),
            },
            &mut |_| true,
            t,
        )
        .unwrap();
        drop(used);
        assert_eq!(registry.collect(), 1);
        // The keys are gone, the fence is not: a restored database cannot
        // bring a lower generation back under the same id.
        assert_eq!(registry.held(), []);
        assert_eq!(registry.channel("used").fence().generation, 4);
        assert_eq!(registry.collect(), 0);
        drop(channel_only);
    }

    #[test]
    fn a_wire_id_must_be_a_slug_and_the_registry_is_capped() {
        let registry = CredentialRegistry::new();
        assert!(registry.try_channel("Not-A-Slug").is_err());
        assert!(registry.try_channel("").is_err());
        // Every handle is in use (a message is being applied to it), so none
        // can make room.
        let in_use: Vec<_> = (0..MAX_KEY_SETS)
            .map(|n| registry.try_channel(&format!("set-{n}")).unwrap())
            .collect();
        assert_eq!(
            registry.try_channel("one-more").unwrap_err(),
            Nack::SetInvalid(TOO_MANY_KEY_SETS)
        );
        // A set already known is still reachable at the cap.
        assert!(registry.try_channel("set-3").is_ok());
        assert_eq!(registry.len(), MAX_KEY_SETS);
        drop(in_use);
    }

    fn empty_set(generation: u64) -> FullSet {
        FullSet {
            epoch: 1,
            generation,
            issued_at: 1_000,
            data: SetData::default(),
            content_sha256: SetData::default().digest(),
        }
    }

    fn live_tombstone() -> Fence {
        Fence {
            epoch: 1,
            generation: 2,
            tombstones: BTreeMap::from([([1; 10], unix_now() + 3_600)]),
            ..Fence::default()
        }
    }

    /// Ids the control plane never reuses must not fill the registry: once a
    /// generation used a set and dropped it, its place can be taken.
    #[test]
    fn a_full_registry_makes_room_by_dropping_an_idle_handle() {
        let registry = CredentialRegistry::new();
        let now = Instant::now();
        for n in 0..MAX_KEY_SETS {
            let id = format!("set-{n:02}");
            let generation = registry.attach(&id);
            registry
                .try_channel(&id)
                .unwrap()
                .apply_full(empty_set(3), &mut ok, now)
                .unwrap();
            drop(generation);
        }
        assert_eq!(registry.collect(), MAX_KEY_SETS);
        assert_eq!(registry.len(), MAX_KEY_SETS);
        let new = registry.try_channel("set-new").unwrap();
        new.apply_full(empty_set(1), &mut ok, now).unwrap();
        assert_eq!(registry.len(), MAX_KEY_SETS, "one idle handle made room");
        assert_eq!(registry.held(), [("set-new".to_string(), 1, 1)]);
        // The smallest idle id went.
        assert!(registry.statuses(now).iter().all(|s| s.key_set != "set-00"));
        // Idle fences are not persisted: the file names only the new set.
        let file = registry.fences_with("set-new", &new.fence());
        assert_eq!(file.keys().collect::<Vec<_>>(), ["set-new"]);
    }

    /// A file written before idle fences were left out can name a full
    /// registry of ids that nothing uses: after a restart they still make
    /// room, and the next file no longer names them.
    #[test]
    fn restored_fences_of_unused_sets_make_room_after_a_restart() {
        let registry = CredentialRegistry::new();
        for n in 0..MAX_KEY_SETS {
            registry
                .try_channel(&format!("old-{n:02}"))
                .unwrap()
                .restore(Fence {
                    epoch: 1,
                    generation: 7,
                    tombstones: BTreeMap::from([([2; 10], 3_000)]),
                    ..Fence::default()
                });
        }
        assert_eq!(registry.len(), MAX_KEY_SETS);
        let new = registry.try_channel("new").unwrap();
        let mut file = BTreeMap::new();
        new.apply_full(
            empty_set(1),
            &mut |f: &Fence| {
                file = registry.fences_with("new", f);
                true
            },
            Instant::now(),
        )
        .unwrap();
        assert_eq!(file.keys().collect::<Vec<_>>(), ["new"]);

        // The next start restores only what the file names.
        let restarted = CredentialRegistry::new();
        for (id, fence) in &file {
            restarted.try_channel(id).unwrap().restore(fence.clone());
        }
        assert_eq!(restarted.len(), 1);
        assert_eq!(restarted.try_channel("new").unwrap().fence().generation, 1);
    }

    /// The fence holds at most 20,000 records of both kinds together: a set
    /// that would take it past that is refused and the old state stays, even
    /// when no id tombstone is involved (remembered certificate hashes count).
    #[test]
    fn the_fence_bound_counts_remembered_certificate_hashes_with_the_tombstones() {
        let hash = |n: u32| {
            let mut bytes = [0u8; 32];
            bytes[..4].copy_from_slice(&n.to_be_bytes());
            bytes
        };
        let remembered = |count: u32| Fence {
            epoch: 1,
            generation: 1,
            tombstones: BTreeMap::new(),
            denied: (0..count).map(|n| (Denied::cert(hash(n)), 5_000)).collect(),
        };
        let one_more = || {
            let mut data = SetData::client_cert();
            data.denied.insert(Denied::spki(hash(0)), 5_000);
            full(1, 2, data)
        };
        let max = u32::try_from(2 * crate::credential_set::MAX_CREDENTIALS).unwrap();

        let registry = CredentialRegistry::new();
        let full_fence = registry.channel("certs");
        full_fence.restore(remembered(max));
        assert_eq!(
            full_fence.apply_full(one_more(), &mut ok, Instant::now()),
            Err(Nack::TooLarge)
        );
        assert_eq!(full_fence.held_state(), None);

        let room_left = registry.channel("more-certs");
        room_left.restore(remembered(max - 1));
        room_left
            .apply_full(one_more(), &mut ok, Instant::now())
            .unwrap();
        assert_eq!(room_left.held_state(), Some((1, 2)));
    }

    /// A handle a generation declares, one that holds a set, and one whose
    /// tombstones still protect a revoked key are never dropped; with only
    /// such handles the registry refuses a new id.
    #[test]
    fn a_handle_in_use_or_with_a_live_tombstone_keeps_its_place() {
        let registry = CredentialRegistry::new();
        let now = Instant::now();
        let declared = registry.attach("declared");
        registry
            .try_channel("held")
            .unwrap()
            .apply_full(empty_set(1), &mut ok, now)
            .unwrap();
        for n in 0..MAX_KEY_SETS - 2 {
            registry
                .try_channel(&format!("revoked-{n:02}"))
                .unwrap()
                .restore(live_tombstone());
        }
        assert_eq!(
            registry.try_channel("one-more").unwrap_err(),
            Nack::SetInvalid(TOO_MANY_KEY_SETS)
        );
        // Their fences survive a restart.
        let file = registry.fences_with("held", &Fence::default());
        assert_eq!(
            file.len(),
            MAX_KEY_SETS - 1,
            "every set but the pending one"
        );
        assert!(file.contains_key("revoked-00"));
        // Once the generation drops the declared set, it makes room.
        drop(declared);
        assert!(registry.try_channel("one-more").is_ok());
        assert_eq!(registry.len(), MAX_KEY_SETS);
        assert!(
            registry
                .statuses(now)
                .iter()
                .all(|s| s.key_set != "declared")
        );
    }

    #[test]
    fn the_per_consumer_cap_counts_what_is_active_at_the_issue_time() {
        let now = Instant::now();
        let mut data = live_set();
        // `acme` holds three active; seven more bring it to ten.
        for n in 0x20..0x27u8 {
            data.credentials
                .insert([n; 10], credential(n, "acme", 2_000));
        }
        let h = KeySetHandle::new("k");
        h.apply_full(full(1, 1, data.clone()), &mut ok, now)
            .unwrap();
        // An eleventh active credential is refused and the old set stays.
        data.credentials
            .insert([0x30; 10], credential(0x30, "acme", 2_000));
        assert!(matches!(
            h.apply_full(full(1, 2, data.clone()), &mut ok, now),
            Err(Nack::SetInvalid(_))
        ));
        assert_eq!(h.held_state(), Some((1, 1)));
        // The same eleventh, already expired at the issue time, is pruned
        // before the count.
        data.credentials
            .insert([0x30; 10], credential(0x30, "acme", 50));
        h.apply_full(full(1, 2, data), &mut ok, now).unwrap();
        assert_eq!(h.held_state(), Some((1, 2)));
    }

    /// Two sets applied from two threads, each persisting through the
    /// registry-wide fence view, must both finish.
    #[test]
    fn applying_two_sets_at_once_does_not_deadlock() {
        const ROUNDS: u64 = 300;
        let registry = Arc::new(CredentialRegistry::new());
        let (tx, rx) = std::sync::mpsc::channel();
        for (own, other) in [("alpha", "beta"), ("beta", "alpha")] {
            let registry = Arc::clone(&registry);
            let tx = tx.clone();
            std::thread::spawn(move || {
                let handle = registry.channel(own);
                let peer = registry.channel(other);
                let now = Instant::now();
                for generation in 1..=ROUNDS {
                    let mut persist = |f: &Fence| {
                        let all = registry.fences_with(own, f);
                        all.contains_key(own)
                    };
                    handle
                        .apply_full(full(1, generation, live_set()), &mut persist, now)
                        .unwrap();
                    // Look at the peer's state too, as a status poll does.
                    let _ = peer.fence();
                    let _ = registry.statuses(now);
                }
                tx.send(own).unwrap();
            });
        }
        for _ in 0..2 {
            rx.recv_timeout(Duration::from_secs(20))
                .expect("both sets finished: no lock-order deadlock");
        }
    }

    /// What a persisted file holds after two sets were applied at once: the
    /// last write must carry the latest fence of both, whatever the order the
    /// two persists ran in.
    #[test]
    fn the_last_persisted_file_holds_the_latest_fence_of_every_set() {
        const ROUNDS: u64 = 60;
        let registry = Arc::new(CredentialRegistry::new());
        let file: Arc<Mutex<BTreeMap<String, Fence>>> = Arc::default();
        let (tx, rx) = std::sync::mpsc::channel();
        let handles: Vec<_> = ["alpha", "beta"]
            .into_iter()
            .map(|own| (own, registry.channel(own)))
            .collect();
        for (own, handle) in handles.clone() {
            let registry = Arc::clone(&registry);
            let file = Arc::clone(&file);
            let tx = tx.clone();
            std::thread::spawn(move || {
                let now = Instant::now();
                for generation in 1..=ROUNDS {
                    let mut persist = |f: &Fence| {
                        let all = registry.fences_with(own, f);
                        // The write takes a moment, as a file write does.
                        std::thread::sleep(Duration::from_micros(300));
                        *file.lock().unwrap() = all;
                        true
                    };
                    handle
                        .apply_full(full(1, generation, live_set()), &mut persist, now)
                        .unwrap();
                }
                tx.send(own).unwrap();
            });
        }
        for _ in 0..2 {
            rx.recv_timeout(Duration::from_secs(30))
                .expect("both sets finished");
        }
        let file = file.lock().unwrap();
        for (own, handle) in &handles {
            let held = handle.fence();
            let written = file.get(*own).expect("the set is in the file");
            assert_eq!(
                (written.epoch, written.generation),
                (held.epoch, held.generation),
                "the file carries the latest fence of {own}"
            );
            assert_eq!(held.generation, ROUNDS);
        }
    }

    /// Deltas built from random operations leave a node in the state a full
    /// set of the final model gives another node.
    #[test]
    fn random_deltas_equal_the_full_set() {
        let mut seed: u64 = 0x9e37_79b9_7f4a_7c15;
        let mut next = move |bound: u64| {
            seed = seed
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            (seed >> 33) % bound
        };
        let now = Instant::now();
        let mut model = live_set();
        let node = KeySetHandle::new("a");
        node.apply_full(full(1, 1, model.clone()), &mut ok, now)
            .unwrap();
        let mut generation = 1u64;
        for step in 0..300u32 {
            let mut d = Delta {
                epoch: 1,
                base_generation: generation,
                generation: generation + 1,
                issued_at: 100,
                ..Delta::default()
            };
            match next(5) {
                0 | 1 => {
                    let n = (10 + next(200)) as u8;
                    let mut c = credential(n, "acme", 5_000 + i64::from(step));
                    c.lookup_id[1] = next(4) as u8;
                    if model.tombstones.contains_key(&c.lookup_id) {
                        continue;
                    }
                    let held = model
                        .credentials
                        .values()
                        .filter(|k| k.consumer == c.consumer && k.lookup_id != c.lookup_id)
                        .count();
                    if held >= crate::credential_set::MAX_CREDENTIALS_PER_CONSUMER {
                        continue;
                    }
                    d.upsert_credentials.push(c);
                }
                2 => {
                    let Some(id) = model.credentials.keys().min().copied() else {
                        continue;
                    };
                    let until = model.credentials[&id].expires_at;
                    d.revoked.push((id, until));
                    d.remove_credentials.push(id);
                }
                3 => {
                    let name = format!("c{}", next(6));
                    let mut c = consumer(&name);
                    c.scopes = Arc::from(vec![format!("s{step}")]);
                    d.upsert_consumers.push(c);
                }
                _ => {
                    let name: Arc<str> = Arc::from(format!("c{}", next(6)).as_str());
                    if !model.consumers.contains_key(&name)
                        || model.credentials.values().any(|c| c.consumer == name)
                    {
                        continue;
                    }
                    d.remove_consumers.push(name);
                }
            }
            model = d.apply_to(&model).unwrap();
            d.result_sha256 = model.digest();
            node.apply_delta(d, &mut ok, now).unwrap();
            generation += 1;
        }
        let other = KeySetHandle::new("b");
        other
            .apply_full(full(1, generation, model.clone()), &mut ok, now)
            .unwrap();
        assert_eq!(node.status(now).entries, other.status(now).entries);
        assert_eq!(node.status(now).generation, other.status(now).generation);
        let a = node.held.load();
        let b = other.held.load();
        assert_eq!(a.as_ref().unwrap().digest, b.as_ref().unwrap().digest);
        assert!(model.credentials.len() > 5, "the run exercised credentials");
    }
}
