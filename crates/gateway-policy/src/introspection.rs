//! Opaque-token introspection (RFC 7662), the parts that need no network
//! (spec 6.3): the token gate, the response checks, the identity of an
//! active answer, the bounded answer cache, the in-flight bound and the
//! pre-authentication miss limiter. The call itself, the deadline, the
//! singleflight and the TLS client are `gateway-runtime`'s; nothing here reads
//! a clock (callers pass `Instant` and `SystemTime`) or opens a socket.
//!
//! The token is the caller's credential: it is never stored, printed or
//! returned. The cache is keyed by `HMAC-SHA-256(per-process random key,
//! token)`, so a memory dump of the cache holds no token and no token can be
//! tested against it offline.

use std::collections::HashMap;
use std::fmt;
use std::net::{IpAddr, Ipv6Addr};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use gateway_config::{ClaimMatch, IntrospectionPolicy};
use openssl::hash::MessageDigest;
use openssl::pkey::{PKey, Private};
use openssl::rand::rand_bytes;
use openssl::sign::Signer;
use serde_json::Value;

use crate::decision::Rejection;
use crate::identity::{Identity, IdentityRules};
use crate::jwt::claim_has_one_of;
use crate::policy_set::not_bearer;
use crate::rate_limit::{Admission, RateLimiter};

/// Longest bearer token an introspection policy forwards to the endpoint, in
/// bytes. Longer tokens are refused (401) without a call.
pub const MAX_TOKEN_BYTES: usize = 4096;
/// Longest introspection response read, in bytes. The reader stops at the cap;
/// it does not read the whole body and then measure it.
pub const MAX_RESPONSE_BYTES: usize = 64 * 1024;
/// How far in the future `nbf` and `iat` of a response may be.
pub const SKEW: Duration = Duration::from_secs(60);
const MAX_SUBJECT_BYTES: usize = 256;

/// Why no token reached the endpoint.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TokenRefusal {
    /// No `Authorization: Bearer` credential was presented.
    Missing,
    /// A Bearer credential that was presented but cannot be used: more than
    /// one line, no token, or a token longer than `MAX_TOKEN_BYTES` or not
    /// `1*( ALPHA / DIGIT / "-" / "." / "_" / "~" / "+" / "/" ) *"="` (the
    /// `b64token` of RFC 6750 section 2.1).
    Malformed,
}

/// The token of an `Authorization: Bearer <token>` credential, with the
/// presence rule of the `jwt` policy. `values` are every `Authorization`
/// header value. No header, or one value of another scheme, means nothing was
/// presented (`Missing`). Anything else that names the `Bearer` scheme, or
/// that is more than one line, was presented and is `Malformed` unless it is
/// one clean `Bearer <token>` whose token is in the `b64token` grammar and at
/// most `MAX_TOKEN_BYTES` long.
pub fn opaque_bearer<'a>(values: &[&'a str]) -> Result<&'a str, TokenRefusal> {
    let value = match values {
        [] => return Err(TokenRefusal::Missing),
        [one] if not_bearer(one) => return Err(TokenRefusal::Missing),
        [one] => one,
        // Two lines were presented, whatever they say.
        _ => return Err(TokenRefusal::Malformed),
    };
    let (scheme, token) = value.split_once(' ').ok_or(TokenRefusal::Malformed)?;
    if !scheme.eq_ignore_ascii_case("bearer") {
        return Err(TokenRefusal::Malformed);
    }
    let token = token.trim_start_matches(' ');
    let name = token.trim_end_matches('=');
    let grammar = !name.is_empty()
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-._~+/".contains(&b));
    if grammar && token.len() <= MAX_TOKEN_BYTES {
        Ok(token)
    } else {
        Err(TokenRefusal::Malformed)
    }
}

/// What an `introspection` policy made of the credential of one request: the
/// input of `PolicySet::decide_with_keys_and_bearer` (spec 7.2, several authenticators
/// on one route).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Bearer {
    /// No `Authorization: Bearer` credential was presented
    /// (`TokenRefusal::Missing`): this authenticator has nothing to say, and
    /// no call was made.
    Absent,
    /// The endpoint vouched for the token.
    Verified(Box<Identity>),
    /// A credential was presented and refused: malformed, inactive, an
    /// unreadable identity, an endpoint that did not answer, or a client over
    /// its miss budget. It refuses the request even if another authenticator
    /// of the route would have vouched for it.
    Failed(Rejection),
}

/// What the endpoint said about one token.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Verdict {
    /// `active: true` and every check passed. `ttl` is how long the answer may
    /// be reused: `min(cache_ttl_seconds, exp - now)`. `None` means it may
    /// serve this request only (no `exp`, or a `cache_ttl_seconds` of 0).
    Active {
        identity: Identity,
        ttl: Option<Duration>,
    },
    /// `active: false`, or an answer that is not for this policy: another
    /// issuer or audience, a token type other than Bearer, expired, not yet
    /// valid.
    Inactive,
    /// An active answer whose subject or identity claims cannot be read
    /// safely (wrong type, oversize, a tenant that is not a slug). 401; not
    /// cached.
    Unreadable,
}

/// A response that is not an answer at all: the caller treats it as an
/// unavailable endpoint (503), never as an inactive token.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ResponseError {
    /// Not a JSON object.
    NotJson,
    /// A JSON object whose `active` is absent or not a boolean (RFC 7662
    /// section 2.2 makes it REQUIRED).
    NoActiveFlag,
}

/// The settings of one policy that this module reads, defaults resolved.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Settings {
    pub issuer: String,
    pub audience: String,
    pub timeout: Duration,
    pub cache_ttl: Duration,
    pub negative_ttl: Duration,
    pub max_cache_entries: usize,
    pub max_in_flight: usize,
    pub miss_limit_per_ip: u64,
    /// `required_claims`: top-level members of an active answer that must hold one of the
    /// listed values (the same match as `jwt.required_claims`).
    pub required_claims: Vec<ClaimMatch>,
}

impl Settings {
    pub fn from_config(policy: &IntrospectionPolicy) -> Self {
        Self {
            issuer: policy.issuer.clone(),
            audience: policy.audience.clone(),
            timeout: Duration::from_millis(policy.timeout_ms()),
            cache_ttl: Duration::from_secs(policy.cache_ttl_seconds()),
            negative_ttl: Duration::from_secs(policy.negative_cache_seconds()),
            max_cache_entries: policy.max_cache_entries() as usize,
            max_in_flight: policy.max_in_flight() as usize,
            miss_limit_per_ip: policy.miss_limit_per_ip(),
            required_claims: policy.required_claims.clone().unwrap_or_default(),
        }
    }
}

/// `HMAC-SHA-256(process key, token)`. Not reversible, not comparable across
/// processes.
#[derive(Clone, Copy, PartialEq, Eq, Hash)]
pub struct TokenHash([u8; 32]);

impl fmt::Debug for TokenHash {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("TokenHash(..)")
    }
}

fn process_key() -> &'static PKey<Private> {
    static KEY: OnceLock<PKey<Private>> = OnceLock::new();
    KEY.get_or_init(|| {
        let mut bytes = [0u8; 32];
        // A process that cannot draw 32 random bytes cannot serve TLS either.
        rand_bytes(&mut bytes).expect("OpenSSL random bytes");
        PKey::hmac(&bytes).expect("HMAC key")
    })
}

/// The bucket of a client address: `introspection:<address>` for IPv4 (an
/// IPv4-mapped IPv6 address counts as its IPv4 address) and
/// `introspection:<prefix>/64` for IPv6, because one subscriber is routinely
/// given a whole /64 and a client that rotates the low 64 bits is one client.
fn miss_key(client_ip: Option<IpAddr>) -> String {
    match client_ip.map(|ip| ip.to_canonical()) {
        Some(IpAddr::V4(ip)) => format!("introspection:{ip}"),
        Some(IpAddr::V6(ip)) => {
            let prefix = u128::from(ip) & (u128::MAX << 64);
            format!("introspection:{}/64", Ipv6Addr::from(prefix))
        }
        None => "introspection:unknown".to_string(),
    }
}

/// A cached answer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Cached {
    Active(Identity),
    Inactive,
}

/// The most memory the answers of one policy may hold, estimated from the
/// stored identities (`Identity::retained_bytes`). It is fixed, not a setting:
/// past it an answer is not cached, the same as in a cache that is full, so
/// the policy asks the endpoint again. At the largest identities the
/// validation allows (about 22 KiB) it holds about 2,900 entries; for typical
/// ones (under 1 KiB) it never binds before `max_cache_entries` does at the
/// default of 10,000.
pub const MAX_CACHE_BYTES: usize = 64 * 1024 * 1024;

/// What an answer without an identity takes: the key, the stored answer and
/// the table slot.
const INACTIVE_ENTRY_BYTES: usize = 400;

fn entry_bytes(answer: &Cached) -> usize {
    match answer {
        Cached::Active(identity) => identity.retained_bytes(),
        Cached::Inactive => INACTIVE_ENTRY_BYTES,
    }
}

#[derive(Debug)]
struct Stored {
    answer: Cached,
    expires: Instant,
    /// `entry_bytes(answer)`, kept so that removing the entry gives it back.
    bytes: usize,
}

#[derive(Debug, Default)]
struct CacheInner {
    map: HashMap<TokenHash, Stored>,
    /// The sum of `bytes` of every entry.
    bytes: usize,
    /// No entry expires before this instant (a lower bound, exact after a
    /// scan). A full cache is scanned only once it has passed, so a flood of
    /// new tokens against a full cache does not scan on every request.
    earliest: Option<Instant>,
}

/// Bounded answer cache, by entries and by estimated bytes. When it is full
/// either way, only expired entries are evicted: an entry that is still valid
/// is never dropped to make room, so a flood of distinct tokens cannot push
/// out the answers of real callers; the new token is verified and not cached.
#[derive(Debug)]
struct TokenCache {
    max_entries: usize,
    max_bytes: usize,
    inner: Mutex<CacheInner>,
}

impl TokenCache {
    fn new(max_entries: usize, max_bytes: usize) -> Self {
        Self {
            max_entries: max_entries.max(1),
            max_bytes,
            inner: Mutex::new(CacheInner::default()),
        }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, CacheInner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn get(&self, hash: &TokenHash, now: Instant) -> Option<Cached> {
        let mut inner = self.lock();
        match inner.map.get(hash) {
            Some(stored) if stored.expires > now => Some(stored.answer.clone()),
            Some(_) => {
                if let Some(stored) = inner.map.remove(hash) {
                    inner.bytes -= stored.bytes;
                }
                None
            }
            None => None,
        }
    }

    /// Whether the answer was stored.
    fn put(&self, hash: TokenHash, answer: Cached, expires: Instant, now: Instant) -> bool {
        let bytes = entry_bytes(&answer);
        let mut inner = self.lock();
        if self.is_full(&inner, &hash, bytes) {
            if inner.earliest.is_none_or(|at| now >= at) {
                inner.map.retain(|_, stored| stored.expires > now);
                inner.bytes = inner.map.values().map(|s| s.bytes).sum();
                inner.earliest = inner.map.values().map(|s| s.expires).min();
            }
            if self.is_full(&inner, &hash, bytes) {
                // An older answer for the same token must not outlive the refusal.
                if let Some(stored) = inner.map.remove(&hash) {
                    inner.bytes -= stored.bytes;
                }
                return false;
            }
        }
        inner.earliest = Some(inner.earliest.map_or(expires, |at| at.min(expires)));
        let stored = Stored {
            answer,
            expires,
            bytes,
        };
        if let Some(old) = inner.map.insert(hash, stored) {
            inner.bytes -= old.bytes;
        }
        inner.bytes += bytes;
        true
    }

    /// Whether storing `bytes` for `hash` would pass the entry or the byte
    /// bound. Replacing the entry of the same token takes its place.
    fn is_full(&self, inner: &CacheInner, hash: &TokenHash, bytes: usize) -> bool {
        let replaced = inner.map.get(hash).map(|stored| stored.bytes);
        let entries = inner.map.len() + usize::from(replaced.is_none());
        let held = inner.bytes - replaced.unwrap_or(0) + bytes;
        entries > self.max_entries || held > self.max_bytes
    }

    fn len(&self) -> usize {
        self.lock().map.len()
    }
}

/// The count of calls in flight for one policy, with a hard limit. A
/// permit is held from before the call starts until the call, and anything
/// it left running, has ended.
#[derive(Debug)]
pub struct InFlight {
    limit: usize,
    count: AtomicUsize,
}

/// Returns its place to the `InFlight` it came from when dropped.
#[derive(Debug)]
pub struct Permit {
    owner: Arc<InFlight>,
}

impl InFlight {
    fn new(limit: usize) -> Arc<Self> {
        Arc::new(Self {
            limit: limit.max(1),
            count: AtomicUsize::new(0),
        })
    }

    fn try_acquire(self: &Arc<Self>) -> Option<Permit> {
        let mut seen = self.count.load(Ordering::Acquire);
        loop {
            if seen >= self.limit {
                return None;
            }
            match self.count.compare_exchange_weak(
                seen,
                seen + 1,
                Ordering::AcqRel,
                Ordering::Acquire,
            ) {
                Ok(_) => {
                    return Some(Permit {
                        owner: Arc::clone(self),
                    });
                }
                Err(now) => seen = now,
            }
        }
    }

    pub fn current(&self) -> usize {
        self.count.load(Ordering::Acquire)
    }
}

impl Drop for Permit {
    fn drop(&mut self) {
        self.owner.count.fetch_sub(1, Ordering::AcqRel);
    }
}

/// The state of one `introspection` policy that survives a reload with the
/// same settings: the answer cache, the in-flight bound and the miss limiter.
/// Shared by every generation that has the policy unchanged.
pub struct Introspection {
    policy_id: String,
    settings: Settings,
    rules: IdentityRules,
    cache: TokenCache,
    in_flight: Arc<InFlight>,
    misses: RateLimiter,
}

/// Settings only: the cache holds answers about callers.
impl fmt::Debug for Introspection {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Introspection")
            .field("policy_id", &self.policy_id)
            .field("settings", &self.settings)
            .field("misses", &self.misses)
            .finish_non_exhaustive()
    }
}

impl Introspection {
    pub fn new(policy: &IntrospectionPolicy) -> Self {
        let settings = Settings::from_config(policy);
        Self {
            policy_id: policy.id.clone(),
            rules: IdentityRules::for_introspection(policy.identity.as_ref())
                .with_forward_credential(policy.forward_credential.unwrap_or(true)),
            cache: TokenCache::new(settings.max_cache_entries, MAX_CACHE_BYTES),
            in_flight: InFlight::new(settings.max_in_flight),
            misses: RateLimiter::per_minute(settings.miss_limit_per_ip),
            settings,
        }
    }

    pub fn policy_id(&self) -> &str {
        &self.policy_id
    }

    pub fn settings(&self) -> &Settings {
        &self.settings
    }

    /// The cache key of `token`.
    pub fn hash(&self, token: &str) -> TokenHash {
        let mut signer = Signer::new(MessageDigest::sha256(), process_key()).expect("HMAC signer");
        let mut out = [0u8; 32];
        signer.update(token.as_bytes()).expect("HMAC update");
        signer.sign(&mut out).expect("HMAC sign");
        TokenHash(out)
    }

    /// The cached answer for `hash`, if one is still valid at `now`.
    pub fn lookup(&self, hash: &TokenHash, now: Instant) -> Option<Cached> {
        self.cache.get(hash, now)
    }

    /// Charges one outbound call to the client's miss bucket
    /// (`introspection:<client ip>`; an IPv6 client by its /64), before the
    /// call is made. Only the request that leads a call is charged: a cache
    /// hit and a request that shares a call in progress never reach it.
    pub fn charge_miss(&self, client_ip: Option<IpAddr>, now: Instant) -> Admission {
        self.misses.check(&miss_key(client_ip), now)
    }

    /// Gives back what `charge_miss` took, for a call that failed or that was
    /// never made (no place for it): an outage of the endpoint must not turn
    /// the clients behind one address from 503 into 429.
    pub fn refund_miss(&self, client_ip: Option<IpAddr>, now: Instant) {
        self.misses.refund(&miss_key(client_ip), now);
    }

    /// A place for one call, or `None` when `max_in_flight` calls are running.
    /// There is no queue: the caller answers 503.
    pub fn acquire(&self) -> Option<Permit> {
        self.in_flight.try_acquire()
    }

    pub fn in_flight(&self) -> usize {
        self.in_flight.current()
    }

    pub fn cache_len(&self) -> usize {
        self.cache.len()
    }

    /// Stores what the endpoint said, if it may be reused: an active answer for
    /// its `ttl`, an inactive one for `negative_cache_seconds`. Returns whether
    /// something was stored (false: not cacheable, or the cache is full of
    /// valid entries).
    pub fn store(&self, hash: TokenHash, verdict: &Verdict, now: Instant) -> bool {
        let (answer, ttl) = match verdict {
            Verdict::Active {
                identity,
                ttl: Some(ttl),
            } => (Cached::Active(identity.clone()), *ttl),
            Verdict::Inactive => (Cached::Inactive, self.settings.negative_ttl),
            Verdict::Active { ttl: None, .. } | Verdict::Unreadable => return false,
        };
        if ttl.is_zero() {
            return false;
        }
        self.cache.put(hash, answer, now + ttl, now)
    }

    /// Reads the body of an HTTP 200 JSON response (RFC 7662 section 2.2).
    /// `wall` is the current time for `exp`, `nbf` and `iat`.
    pub fn read(&self, body: &[u8], wall: SystemTime) -> Result<Verdict, ResponseError> {
        let Ok(Value::Object(response)) = serde_json::from_slice::<Value>(body) else {
            return Err(ResponseError::NotJson);
        };
        match response.get("active") {
            Some(Value::Bool(false)) => return Ok(Verdict::Inactive),
            Some(Value::Bool(true)) => {}
            _ => return Err(ResponseError::NoActiveFlag),
        }
        let s = &self.settings;
        if response.get("iss").and_then(Value::as_str) != Some(s.issuer.as_str()) {
            return Ok(Verdict::Inactive);
        }
        let audience_ok = match response.get("aud") {
            Some(Value::String(aud)) => aud == &s.audience,
            Some(Value::Array(auds)) => auds.iter().any(|a| a.as_str() == Some(&s.audience)),
            _ => false,
        };
        if !audience_ok {
            return Ok(Verdict::Inactive);
        }
        match response.get("token_type") {
            None => {}
            Some(Value::String(kind)) if kind.eq_ignore_ascii_case("bearer") => {}
            Some(_) => return Ok(Verdict::Inactive),
        }
        // The kind of token, for an identity provider that says it in a member of its own
        // (Keycloak `typ`, Cognito `token_use`): an ID or refresh token is not an access token.
        if s.required_claims
            .iter()
            .any(|required| !claim_has_one_of(&response, required))
        {
            return Ok(Verdict::Inactive);
        }
        let Ok(now) = wall.duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()) else {
            return Ok(Verdict::Inactive);
        };
        let skew = SKEW.as_secs_f64();
        let date = |name: &str| match response.get(name) {
            None => Ok(None),
            Some(value) => value.as_f64().filter(|v| v.is_finite()).map(Some).ok_or(()),
        };
        let (Ok(exp), Ok(nbf), Ok(iat)) = (date("exp"), date("nbf"), date("iat")) else {
            return Ok(Verdict::Inactive);
        };
        if exp.is_some_and(|exp| now >= exp)
            || nbf.is_some_and(|nbf| nbf > now + skew)
            || iat.is_some_and(|iat| iat > now + skew)
        {
            return Ok(Verdict::Inactive);
        }
        let Some(subject) = response
            .get("sub")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty() && s.len() <= MAX_SUBJECT_BYTES)
            .filter(|s| !s.chars().any(char::is_control))
        else {
            return Ok(Verdict::Unreadable);
        };
        let Ok(identity) = self
            .rules
            .extract(&self.policy_id, subject.to_string(), &response)
        else {
            return Ok(Verdict::Unreadable);
        };
        // `exp` is what makes an answer reusable: without it the answer serves this
        // request only, because nothing says when the token stops being valid.
        // The smaller of the two is chosen in seconds as a float, before it becomes a
        // `Duration`: an `exp` far beyond what a `Duration` holds must not panic.
        let ttl = exp.map(|exp| {
            let seconds = (exp - now).clamp(0.0, self.settings.cache_ttl.as_secs_f64());
            Duration::from_secs_f64(seconds)
        });
        Ok(Verdict::Active {
            identity,
            ttl: ttl.filter(|ttl| !ttl.is_zero()),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::identity::AuthMethod;

    fn identity(scopes: usize) -> Identity {
        Identity {
            policy_id: "intro".into(),
            method: AuthMethod::Introspection,
            subject: "alice".into(),
            consumer: None,
            tenant: Arc::from("default"),
            scopes: (0..scopes).map(|n| format!("{n:0>120}")).collect(),
            roles: Arc::from(Vec::new()),
            claims: Arc::from(Vec::new()),
            credential_id: None,
            forward: false,
            forward_credential: true,
        }
    }

    fn hash(n: u8) -> TokenHash {
        TokenHash([n; 32])
    }

    #[test]
    fn the_size_of_an_answer_follows_the_lengths_of_what_it_holds() {
        let small = entry_bytes(&Cached::Active(identity(0)));
        let big = entry_bytes(&Cached::Active(identity(10)));
        assert_eq!(big - small, 10 * (24 + 120));
        assert_eq!(entry_bytes(&Cached::Inactive), INACTIVE_ENTRY_BYTES);
    }

    #[test]
    fn past_the_byte_budget_an_answer_is_not_cached_and_nothing_valid_is_dropped() {
        let each = entry_bytes(&Cached::Active(identity(10)));
        let cache = TokenCache::new(1000, 3 * each);
        let start = Instant::now();
        let until = start + Duration::from_secs(60);
        for n in 0..3 {
            assert!(cache.put(hash(n), Cached::Active(identity(10)), until, start));
        }
        assert!(!cache.put(hash(9), Cached::Active(identity(10)), until, start));
        assert_eq!(cache.len(), 3);
        assert!(cache.get(&hash(0), start).is_some());
        assert!(cache.get(&hash(9), start).is_none());
    }

    #[test]
    fn a_small_answer_still_fits_when_a_large_one_did_not() {
        let big = entry_bytes(&Cached::Active(identity(10)));
        let cache = TokenCache::new(1000, big + INACTIVE_ENTRY_BYTES + 10);
        let start = Instant::now();
        let until = start + Duration::from_secs(60);
        assert!(cache.put(hash(1), Cached::Active(identity(10)), until, start));
        assert!(!cache.put(hash(2), Cached::Active(identity(10)), until, start));
        assert!(cache.put(hash(3), Cached::Inactive, until, start));
        assert_eq!(cache.len(), 2);
    }

    #[test]
    fn expired_answers_give_their_bytes_back_to_the_budget() {
        let each = entry_bytes(&Cached::Active(identity(10)));
        let cache = TokenCache::new(1000, 2 * each);
        let start = Instant::now();
        let until = start + Duration::from_secs(10);
        assert!(cache.put(hash(1), Cached::Active(identity(10)), until, start));
        assert!(cache.put(hash(2), Cached::Active(identity(10)), until, start));
        assert!(!cache.put(hash(3), Cached::Active(identity(10)), until, start));
        // Read after its expiry, an entry is dropped and its bytes are free again.
        let later = start + Duration::from_secs(11);
        assert!(cache.get(&hash(1), later).is_none());
        assert!(cache.put(
            hash(3),
            Cached::Active(identity(10)),
            later + Duration::from_secs(10),
            later
        ));
        // A scan for room at the byte bound drops the other expired entry too.
        assert!(cache.put(
            hash(4),
            Cached::Active(identity(10)),
            later + Duration::from_secs(10),
            later
        ));
        assert_eq!(cache.len(), 2);
    }

    #[test]
    fn a_replaced_answer_takes_the_place_of_the_old_one_in_the_budget() {
        let each = entry_bytes(&Cached::Active(identity(10)));
        let cache = TokenCache::new(1000, each);
        let start = Instant::now();
        let until = start + Duration::from_secs(60);
        assert!(cache.put(hash(1), Cached::Active(identity(10)), until, start));
        assert!(cache.put(hash(1), Cached::Active(identity(10)), until, start));
        assert_eq!(cache.len(), 1);
        assert_eq!(cache.lock().bytes, each);
    }

    #[test]
    fn a_replacement_that_does_not_fit_removes_the_old_answer() {
        let small = entry_bytes(&Cached::Active(identity(1)));
        let cache = TokenCache::new(1000, small + 10);
        let start = Instant::now();
        let until = start + Duration::from_secs(60);
        assert!(cache.put(hash(1), Cached::Active(identity(1)), until, start));
        assert!(!cache.put(hash(1), Cached::Active(identity(10)), until, start));
        assert!(cache.get(&hash(1), start).is_none());
        assert_eq!(cache.lock().bytes, 0);
    }
}
