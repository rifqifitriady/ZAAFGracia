use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use gateway_policy::{Admission, RateLimiter};

fn allowed(limiter: &RateLimiter, key: &str, now: Instant, n: usize) -> usize {
    (0..n)
        .filter(|_| limiter.check(key, now) == Admission::Allowed)
        .count()
}

#[test]
fn burst_then_limited_with_retry_after() {
    let limiter = RateLimiter::new(2, 5);
    let t0 = Instant::now();
    assert_eq!(allowed(&limiter, "a", t0, 5), 5);
    assert_eq!(
        limiter.check("a", t0),
        Admission::Limited {
            retry_after_secs: 1
        }
    );
}

#[test]
fn refills_at_rate_and_never_above_burst() {
    let limiter = RateLimiter::new(2, 5);
    let t0 = Instant::now();
    assert_eq!(allowed(&limiter, "a", t0, 5), 5);
    // 1.5 s at 2 tokens/s refills 3 tokens.
    assert_eq!(
        allowed(&limiter, "a", t0 + Duration::from_millis(1500), 10),
        3
    );
    // An hour later the bucket holds burst tokens, not more.
    assert_eq!(
        allowed(&limiter, "a", t0 + Duration::from_secs(3600), 10),
        5
    );
}

#[test]
fn admitted_count_is_bounded_by_burst_plus_rate_times_elapsed() {
    let (rate, burst) = (3u64, 4u64);
    let limiter = RateLimiter::new(rate, burst);
    let t0 = Instant::now();
    let mut admitted = 0u64;
    // 10 requests every 100 ms for 5 s.
    for step in 0..=50u64 {
        let now = t0 + Duration::from_millis(step * 100);
        admitted += allowed(&limiter, "a", now, 10) as u64;
        let bound = burst + rate * step / 10;
        assert!(admitted <= bound, "step {step}: {admitted} > {bound}");
    }
    assert_eq!(admitted, burst + rate * 5);
}

#[test]
fn keys_have_independent_buckets() {
    let limiter = RateLimiter::new(1, 2);
    let t0 = Instant::now();
    assert_eq!(allowed(&limiter, "a", t0, 5), 2);
    assert_eq!(allowed(&limiter, "b", t0, 5), 2);
}

#[test]
fn retry_after_rounds_up_to_whole_seconds() {
    let limiter = RateLimiter::new(1, 1);
    let t0 = Instant::now();
    assert_eq!(limiter.check("a", t0), Admission::Allowed);
    assert_eq!(
        limiter.check("a", t0 + Duration::from_millis(100)),
        Admission::Limited {
            retry_after_secs: 1
        }
    );
    let slow = RateLimiter::new(1, 3);
    assert_eq!(allowed(&slow, "a", t0, 3), 3);
    assert_eq!(
        slow.check("a", t0),
        Admission::Limited {
            retry_after_secs: 1
        }
    );
}

#[test]
fn an_older_timestamp_adds_no_tokens() {
    let limiter = RateLimiter::new(10, 1);
    let t1 = Instant::now() + Duration::from_secs(10);
    assert_eq!(limiter.check("a", t1), Admission::Allowed);
    assert!(matches!(
        limiter.check("a", t1 - Duration::from_secs(5)),
        Admission::Limited { .. }
    ));
}

#[test]
fn concurrent_requests_never_exceed_burst() {
    let limiter = Arc::new(RateLimiter::new(1, 50));
    let now = Instant::now();
    let admitted = Arc::new(AtomicU64::new(0));
    let threads: Vec<_> = (0..8)
        .map(|_| {
            let limiter = Arc::clone(&limiter);
            let admitted = Arc::clone(&admitted);
            std::thread::spawn(move || {
                for _ in 0..200 {
                    if limiter.check("shared", now) == Admission::Allowed {
                        admitted.fetch_add(1, Ordering::Relaxed);
                    }
                }
            })
        })
        .collect();
    for t in threads {
        t.join().unwrap();
    }
    assert_eq!(admitted.load(Ordering::Relaxed), 50);
}

#[test]
fn full_table_evicts_only_refilled_buckets() {
    // One shard holding two keys.
    let limiter = RateLimiter::with_shards(1, 2, 2, 1);
    let t0 = Instant::now();
    assert_eq!(limiter.check("a", t0), Admission::Allowed); // a: 1 of 2 left
    assert_eq!(limiter.check("b", t0), Admission::Allowed); // b: 1 of 2 left
    // No bucket has refilled, so a new key cannot get one: limited, not let through.
    assert_eq!(
        limiter.check("c", t0),
        Admission::Limited {
            retry_after_secs: 2
        }
    );
    // After a and b refill they are evictable, and c gets a fresh bucket.
    let later = t0 + Duration::from_secs(5);
    assert_eq!(limiter.check("c", later), Admission::Allowed);
    // `a`'s partial state was evicted only once it was full, so it is fresh too.
    assert_eq!(allowed(&limiter, "a", later, 5), 2);
}
