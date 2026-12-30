//! Per-node token buckets.
//!
//! Each key owns a bucket of capacity `burst` that refills at `rate` tokens
//! per second on the monotonic clock and starts full. A request costs one
//! token. State is bounded: when a shard is full, only buckets that have
//! refilled completely (indistinguishable from a fresh bucket) are evicted;
//! a key that cannot get a bucket is limited rather than let through.
//! Each shard remembers the earliest instant one of its buckets can be full
//! again, so a full shard is scanned only once that instant has passed.

use std::collections::HashMap;
use std::collections::hash_map::RandomState;
use std::fmt;
use std::hash::BuildHasher;
use std::sync::Mutex;
use std::time::{Duration, Instant};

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

#[derive(Default)]
struct Shard {
    buckets: HashMap<String, Bucket>,
    /// No bucket of this shard is full again before this instant: exact
    /// after a scan, then only lowered by new buckets (spending a token
    /// moves a bucket's instant later, so it stays a lower bound). `None`
    /// until the first scan.
    next_evictable_at: Option<Instant>,
    #[cfg(test)]
    scans: usize,
}

pub struct RateLimiter {
    rate: f64,
    burst: f64,
    max_per_shard: usize,
    hasher: RandomState,
    shards: Vec<Mutex<Shard>>,
}

/// Settings only: tracked keys are client addresses and subjects.
impl fmt::Debug for RateLimiter {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RateLimiter")
            .field("rate", &self.rate)
            .field("burst", &self.burst)
            .field("max_per_shard", &self.max_per_shard)
            .field("shards", &self.shards.len())
            .finish_non_exhaustive()
    }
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
        Self::build(
            rate_per_second.max(1) as f64,
            burst.max(1) as f64,
            max_per_shard,
            shards,
        )
    }

    /// `limit` requests per minute, in a bucket of `limit` tokens that starts
    /// full and refills at `limit / 60` tokens per second (the introspection
    /// miss limiter, `miss_limit_per_ip`, spec 6.3).
    pub fn per_minute(limit: u64) -> Self {
        Self::build(
            limit.max(1) as f64 / 60.0,
            limit.max(1) as f64,
            MAX_TRACKED_KEYS / SHARDS,
            SHARDS,
        )
    }

    fn build(rate: f64, burst: f64, max_per_shard: usize, shards: usize) -> Self {
        Self {
            rate,
            burst,
            max_per_shard: max_per_shard.max(1),
            hasher: RandomState::new(),
            shards: (0..shards.max(1))
                .map(|_| Mutex::new(Shard::default()))
                .collect(),
        }
    }

    /// Takes one token from `key`'s bucket at time `now`.
    pub fn check(&self, key: &str, now: Instant) -> Admission {
        let index = (self.hasher.hash_one(key) as usize) % self.shards.len();
        let mut shard = self.shards[index].lock().unwrap_or_else(|e| e.into_inner());
        if let Some(bucket) = shard.buckets.get_mut(key) {
            self.refill(bucket, now);
            return self.take(bucket);
        }
        if shard.buckets.len() >= self.max_per_shard {
            if shard.next_evictable_at.is_none_or(|at| now >= at) {
                self.evict_refilled(&mut shard, now);
            }
            if shard.buckets.len() >= self.max_per_shard {
                let wait = shard
                    .next_evictable_at
                    .map_or(Duration::ZERO, |at| at.saturating_duration_since(now));
                return Admission::Limited {
                    retry_after_secs: whole_seconds(wait.as_secs_f64()),
                };
            }
        }
        let mut bucket = Bucket {
            tokens: self.burst,
            updated: now,
        };
        let admission = self.take(&mut bucket);
        let full_at = self.full_at(&bucket);
        shard.next_evictable_at = shard.next_evictable_at.map(|at| at.min(full_at));
        shard.buckets.insert(key.to_string(), bucket);
        admission
    }

    /// Gives one token back to `key`'s bucket (never above `burst`): a charge
    /// that bought nothing. The introspection miss limiter refunds a call that
    /// failed or that was never made. A key without a bucket (dropped because
    /// it had refilled completely) has nothing to take back.
    pub fn refund(&self, key: &str, now: Instant) {
        let index = (self.hasher.hash_one(key) as usize) % self.shards.len();
        let mut shard = self.shards[index].lock().unwrap_or_else(|e| e.into_inner());
        let full_at = match shard.buckets.get_mut(key) {
            Some(bucket) => {
                self.refill(bucket, now);
                bucket.tokens = (bucket.tokens + 1.0).min(self.burst);
                self.full_at(bucket)
            }
            None => return,
        };
        // A refund moves the instant at which the bucket is full again earlier.
        shard.next_evictable_at = shard.next_evictable_at.map(|at| at.min(full_at));
    }

    /// Drops every completely refilled bucket and records when the earliest
    /// remaining one will be full.
    fn evict_refilled(&self, shard: &mut Shard, now: Instant) {
        let mut next: Option<Instant> = None;
        shard.buckets.retain(|_, b| {
            let mut refilled = *b;
            self.refill(&mut refilled, now);
            let keep = refilled.tokens < self.burst;
            if keep {
                let full_at = self.full_at(b);
                next = Some(next.map_or(full_at, |n| n.min(full_at)));
            }
            keep
        });
        shard.next_evictable_at = next;
        #[cfg(test)]
        {
            shard.scans += 1;
        }
    }

    /// When `bucket` will hold `burst` tokens again if nothing spends them.
    fn full_at(&self, bucket: &Bucket) -> Instant {
        let missing = (self.burst - bucket.tokens).max(0.0);
        bucket.updated + Duration::from_secs_f64(missing / self.rate)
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
                retry_after_secs: whole_seconds((1.0 - bucket.tokens) / self.rate),
            }
        }
    }
}

/// `seconds` rounded up to whole seconds, at least 1 (for `Retry-After`).
fn whole_seconds(seconds: f64) -> u64 {
    (seconds.ceil() as u64).max(1)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_refunded_token_can_be_spent_again_and_never_exceeds_the_burst() {
        let limiter = RateLimiter::per_minute(2);
        let t0 = Instant::now();
        assert_eq!(limiter.check("a", t0), Admission::Allowed);
        assert_eq!(limiter.check("a", t0), Admission::Allowed);
        assert!(matches!(limiter.check("a", t0), Admission::Limited { .. }));
        limiter.refund("a", t0);
        assert_eq!(limiter.check("a", t0), Admission::Allowed);
        assert!(matches!(limiter.check("a", t0), Admission::Limited { .. }));
        // Refunds on a bucket that is not empty stop at the burst.
        limiter.refund("a", t0);
        limiter.refund("a", t0);
        limiter.refund("a", t0);
        assert_eq!(limiter.check("a", t0), Admission::Allowed);
        assert_eq!(limiter.check("a", t0), Admission::Allowed);
        assert!(matches!(limiter.check("a", t0), Admission::Limited { .. }));
        // A key that was never charged has nothing to refund.
        limiter.refund("never-seen", t0);
        assert_eq!(limiter.check("never-seen", t0), Admission::Allowed);
    }

    fn scans(limiter: &RateLimiter) -> usize {
        limiter.shards[0].lock().unwrap().scans
    }

    #[test]
    fn a_full_shard_is_not_rescanned_before_a_bucket_can_be_full() {
        let limiter = RateLimiter::with_shards(1, 10, 2, 1);
        let t0 = Instant::now();
        assert_eq!(limiter.check("a", t0), Admission::Allowed); // full at t0 + 1 s
        for _ in 0..5 {
            assert_eq!(limiter.check("b", t0), Admission::Allowed); // full at t0 + 5 s
        }
        let soon = t0 + Duration::from_millis(500);
        for i in 0..1000 {
            assert_eq!(
                limiter.check(&format!("new-{i}"), soon),
                Admission::Limited {
                    retry_after_secs: 1
                }
            );
        }
        assert_eq!(scans(&limiter), 1);
        // Spending keeps the bound a lower bound: `a` is not full at t0 + 1 s
        // any more (now t0 + 2 s), so that scan evicts nothing and records
        // the true instant; the next new key does not scan again.
        assert_eq!(limiter.check("a", soon), Admission::Allowed);
        let later = t0 + Duration::from_secs(1);
        assert!(matches!(
            limiter.check("c", later),
            Admission::Limited { .. }
        ));
        assert_eq!(scans(&limiter), 2);
        assert!(matches!(
            limiter.check("d", later),
            Admission::Limited { .. }
        ));
        assert_eq!(scans(&limiter), 2);
        assert_eq!(
            limiter.check("c", t0 + Duration::from_secs(3)),
            Admission::Allowed
        );
        assert_eq!(scans(&limiter), 3);
    }
}
