//! JWKS documents and their freshness.
//!
//! Only RSA public signing keys with a `kid` are kept; other keys are
//! ignored, and a `kid` that appears twice with different keys is dropped
//! because it would be ambiguous. Keys come only from the configured
//! `jwks_url`, never from a token.

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use openssl::bn::BigNum;
use openssl::pkey::{PKey, Public};
use openssl::rsa::Rsa;
use serde_json::Value;

/// Largest JWKS body accepted from the network.
pub const MAX_JWKS_BYTES: usize = 256 * 1024;
/// Most `keys` entries a document may have.
pub const MAX_JWKS_ENTRIES: usize = 64;
const MIN_RSA_BITS: u32 = 2048;
const MAX_RSA_BITS: u32 = 8192;
const MAX_KID_BYTES: usize = 256;
/// Smallest public exponent accepted (NIST SP 800-56B); `e = 1` would make
/// every PKCS#1 v1.5 encoding a valid signature.
const MIN_RSA_EXPONENT: u32 = 65_537;
/// JWK members that only a private key has (RFC 7518 section 6.3.2).
const PRIVATE_MEMBERS: [&str; 7] = ["d", "p", "q", "dp", "dq", "qi", "oth"];
/// Smallest gap between two refreshes triggered by an unknown `kid`.
pub const EARLY_REFRESH_INTERVAL: Duration = Duration::from_secs(10);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JwksError {
    TooLarge,
    NotJwks,
    NoUsableKeys,
}

/// Verified-usable RSA public keys by `kid`.
#[derive(Clone)]
pub struct KeySet {
    keys: HashMap<String, PKey<Public>>,
}

impl std::fmt::Debug for KeySet {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("KeySet")
            .field("keys", &self.keys.len())
            .finish()
    }
}

impl KeySet {
    pub fn parse(bytes: &[u8]) -> Result<Self, JwksError> {
        if bytes.len() > MAX_JWKS_BYTES {
            return Err(JwksError::TooLarge);
        }
        let document: Value = serde_json::from_slice(bytes).map_err(|_| JwksError::NotJwks)?;
        let entries = document
            .get("keys")
            .and_then(Value::as_array)
            .ok_or(JwksError::NotJwks)?;
        if entries.len() > MAX_JWKS_ENTRIES {
            return Err(JwksError::TooLarge);
        }
        let mut keys: HashMap<String, PKey<Public>> = HashMap::new();
        let mut duplicated = HashSet::new();
        for entry in entries {
            let Some((kid, key)) = rsa_signing_key(entry) else {
                continue;
            };
            // The same key listed twice is harmless; two different keys
            // under one kid would let the document's order pick the key.
            if let Some(previous) = keys.insert(kid.clone(), key)
                && !keys[&kid].public_eq(&previous)
            {
                duplicated.insert(kid);
            }
        }
        for kid in &duplicated {
            keys.remove(kid);
        }
        if keys.is_empty() {
            return Err(JwksError::NoUsableKeys);
        }
        Ok(Self { keys })
    }

    pub fn get(&self, kid: &str) -> Option<&PKey<Public>> {
        self.keys.get(kid)
    }

    pub fn len(&self) -> usize {
        self.keys.len()
    }

    pub fn is_empty(&self) -> bool {
        self.keys.is_empty()
    }
}

fn rsa_signing_key(entry: &Value) -> Option<(String, PKey<Public>)> {
    let text = |name: &str| entry.get(name).and_then(Value::as_str);
    if text("kty")? != "RSA" {
        return None;
    }
    // A published private key would let anyone sign tokens.
    if PRIVATE_MEMBERS.iter().any(|m| entry.get(m).is_some()) {
        return None;
    }
    if entry.get("use").is_some() && text("use") != Some("sig") {
        return None;
    }
    if entry.get("alg").is_some() && text("alg") != Some("RS256") {
        return None;
    }
    if let Some(ops) = entry.get("key_ops") {
        let ops = ops.as_array()?;
        if !ops.iter().any(|op| op.as_str() == Some("verify")) {
            return None;
        }
    }
    let kid = text("kid")?;
    if kid.is_empty() || kid.len() > MAX_KID_BYTES {
        return None;
    }
    let n = BigNum::from_slice(&URL_SAFE_NO_PAD.decode(text("n")?).ok()?).ok()?;
    let e = URL_SAFE_NO_PAD.decode(text("e")?).ok()?;
    // A public exponent is odd, at least 65537 and below 2^64 (65537 in
    // practice); an RSA modulus is odd.
    if e.is_empty() || e.len() > 8 {
        return None;
    }
    let e = BigNum::from_slice(&e).ok()?;
    if e < BigNum::from_u32(MIN_RSA_EXPONENT).ok()? || !e.is_bit_set(0) || !n.is_bit_set(0) {
        return None;
    }
    if !(MIN_RSA_BITS..=MAX_RSA_BITS).contains(&(n.num_bits() as u32)) {
        return None;
    }
    let rsa = Rsa::from_public_components(n, e).ok()?;
    Some((kid.to_string(), PKey::from_rsa(rsa).ok()?))
}

/// The last good key set of one JWT policy and when it was fetched, on the
/// monotonic clock. Never fetches anything itself.
#[derive(Debug)]
pub struct JwksCache {
    refresh: Duration,
    max_stale: Duration,
    state: Mutex<CacheState>,
}

#[derive(Debug, Default)]
struct CacheState {
    current: Option<(Arc<KeySet>, Instant)>,
    early_requested: bool,
    last_early: Option<Instant>,
}

impl JwksCache {
    pub fn new(refresh_seconds: u64, max_stale_seconds: u64) -> Self {
        Self {
            refresh: Duration::from_secs(refresh_seconds),
            max_stale: Duration::from_secs(max_stale_seconds),
            state: Mutex::new(CacheState::default()),
        }
    }

    fn state(&self) -> std::sync::MutexGuard<'_, CacheState> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The keys to validate with at `now`, or `None` (fail closed) when no
    /// fetch has succeeded yet or the last success is older than
    /// `max_stale_seconds`.
    pub fn keys(&self, now: Instant) -> Option<Arc<KeySet>> {
        let state = self.state();
        let (keys, fetched) = state.current.as_ref()?;
        (now.saturating_duration_since(*fetched) <= self.max_stale).then(|| Arc::clone(keys))
    }

    /// Time since the last successful fetch; `None` before the first one.
    pub fn age(&self, now: Instant) -> Option<Duration> {
        let state = self.state();
        state
            .current
            .as_ref()
            .map(|(_, fetched)| now.saturating_duration_since(*fetched))
    }

    /// Records a successful fetch.
    pub fn store(&self, keys: KeySet, now: Instant) {
        let mut state = self.state();
        state.current = Some((Arc::new(keys), now));
        state.early_requested = false;
    }

    /// True when the refresher should fetch at `now`: nothing fetched yet,
    /// the refresh interval or three quarters of `max_stale_seconds`
    /// (whole seconds, at least 1 s, whichever is shorter) has passed, or an
    /// early refresh was requested. Starting the fetch before `max_stale`
    /// keeps it from being in flight exactly as the keys go stale when
    /// `max_stale_seconds <= refresh_seconds`. After a failed fetch the
    /// caller retries on its own schedule.
    pub fn refresh_due(&self, now: Instant) -> bool {
        let stale_margin = Duration::from_secs((self.max_stale.as_secs() * 3 / 4).max(1));
        let interval = self.refresh.min(stale_margin);
        let state = self.state();
        state.early_requested
            || state
                .current
                .as_ref()
                .is_none_or(|(_, fetched)| now.saturating_duration_since(*fetched) >= interval)
    }

    /// Asks for one early refresh because a token named an unknown `kid`.
    /// Rate-limited to one per `EARLY_REFRESH_INTERVAL`; returns whether
    /// this call requested it.
    pub fn request_early_refresh(&self, now: Instant) -> bool {
        let mut state = self.state();
        if state
            .last_early
            .is_some_and(|last| now.saturating_duration_since(last) < EARLY_REFRESH_INTERVAL)
        {
            return false;
        }
        state.last_early = Some(now);
        state.early_requested = true;
        true
    }

    /// Clears an early-refresh request after a fetch attempt, successful or not.
    pub fn clear_early_request(&self) {
        self.state().early_requested = false;
    }
}
