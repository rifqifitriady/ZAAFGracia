//! Per-node token buckets.
//!
//! Each key owns a bucket of capacity `burst` that refills at `rate` tokens
//! per second on the monotonic clock and starts full. A request costs one
//! token. State is bounded: when a shard is full, only buckets that have
//! refilled completely (indistinguishable from a fresh bucket) are evicted;
//! a key that cannot get a bucket is limited rather than let through.

use std::collections::HashMap;
use std::collections::hash_map::RandomState;
use std::hash::BuildHasher;
use std::sync::Mutex;
use std::time::Instant;

/// Upper bound on tracked keys per rate-limit policy.
pub const MAX_TRACKED_KEYS: usize = 100_000;
const SHARDS: usize = 16;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Admission {
    Allowed,
    /// Rejected; the client may retry after this many whole seconds (≥ 1).
    Limited {
        retry_after_secs: u64,
    },
}

#[derive(Debug, Clone, Copy)]
struct Bucket {
    tokens: f64,
    updated: Instant,
}

#[derive(Debug)]
pub struct RateLimiter {
    rate: f64,
    burst: f64,
    max_per_shard: usize,
    hasher: RandomState,
    shards: Vec<Mutex<HashMap<String, Bucket>>>,
}

impl RateLimiter {
    /// `rate_per_second` and `burst` are ≥ 1 (the schema enforces it).
    pub fn new(rate_per_second: u64, burst: u64) -> Self {
        Self::with_shards(rate_per_second, burst, MAX_TRACKED_KEYS / SHARDS, SHARDS)
    }

    /// Explicit sharding, for tests that need a small, predictable bound.
    pub fn with_shards(
        rate_per_second: u64,
        burst: u64,
        max_per_shard: usize,
        shards: usize,
    ) -> Self {
        Self {
            rate: rate_per_second.max(1) as f64,
            burst: burst.max(1) as f64,
            max_per_shard: max_per_shard.max(1),
            hasher: RandomState::new(),
            shards: (0..shards.max(1))
                .map(|_| Mutex::new(HashMap::new()))
                .collect(),
        }
    }

    /// Takes one token from `key`'s bucket at time `now`.
    pub fn check(&self, key: &str, now: Instant) -> Admission {
        let shard = (self.hasher.hash_one(key) as usize) % self.shards.len();
        let mut buckets = self.shards[shard].lock().unwrap_or_else(|e| e.into_inner());
        if let Some(bucket) = buckets.get_mut(key) {
            self.refill(bucket, now);
            return self.take(bucket);
        }
        if buckets.len() >= self.max_per_shard {
            buckets.retain(|_, b| {
                let mut b = *b;
                self.refill(&mut b, now);
                b.tokens < self.burst
            });
            if buckets.len() >= self.max_per_shard {
                return Admission::Limited {
                    retry_after_secs: self.seconds_for(self.burst),
                };
            }
        }
        let mut bucket = Bucket {
            tokens: self.burst,
            updated: now,
        };
        let admission = self.take(&mut bucket);
        buckets.insert(key.to_string(), bucket);
        admission
    }

    fn refill(&self, bucket: &mut Bucket, now: Instant) {
        // Callers read the clock before taking the lock, so `now` can be a
        // little older than the last update: that adds nothing.
        let elapsed = now.saturating_duration_since(bucket.updated).as_secs_f64();
        bucket.tokens = (bucket.tokens + elapsed * self.rate).min(self.burst);
        if now > bucket.updated {
            bucket.updated = now;
        }
    }

    fn take(&self, bucket: &mut Bucket) -> Admission {
        if bucket.tokens >= 1.0 {
            bucket.tokens -= 1.0;
            Admission::Allowed
        } else {
            Admission::Limited {
                retry_after_secs: self.seconds_for(1.0 - bucket.tokens),
            }
        }
    }

    /// Whole seconds (≥ 1) until `tokens` more tokens have refilled.
    fn seconds_for(&self, tokens: f64) -> u64 {
        ((tokens / self.rate).ceil() as u64).max(1)
    }
}
