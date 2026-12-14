//! Reconnect backoff (spec §10): after the n-th consecutive failed or ended
//! stream, wait `uniform(0.5·b, b)` with `b = min(60 s, 1 s · 2^(n−1))`. The
//! count resets after a stream stayed open 60 s (counted from the answer to
//! Hello), and on SIGHUP.

use std::time::Duration;

pub const BASE: Duration = Duration::from_secs(1);
pub const CAP: Duration = Duration::from_secs(60);
/// A stream open at least this long resets the count.
pub const STABLE_STREAM: Duration = Duration::from_secs(60);

/// The base delay `b` for the n-th consecutive failure (n ≥ 1).
pub fn base(n: u32) -> Duration {
    let doublings = n.saturating_sub(1).min(16);
    (BASE * 2u32.pow(doublings)).min(CAP)
}

/// xorshift64*: enough for jitter, seeded per process.
struct Rng(u64);

impl Rng {
    fn next_unit(&mut self) -> f64 {
        let mut x = self.0;
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        self.0 = x;
        (x.wrapping_mul(0x2545_F491_4F6C_DD1D) >> 11) as f64 / (1u64 << 53) as f64
    }
}

pub struct Backoff {
    failures: u32,
    stable: Duration,
    rng: Rng,
}

impl Backoff {
    /// `seed` 0 is replaced, xorshift needs a non-zero state.
    pub fn new(seed: u64) -> Self {
        Self {
            failures: 0,
            stable: STABLE_STREAM,
            rng: Rng(if seed == 0 {
                0x9E37_79B9_7F4A_7C15
            } else {
                seed
            }),
        }
    }

    /// A seed from the clock and the process id.
    pub fn from_entropy() -> Self {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos() as u64)
            .unwrap_or(1);
        Self::new(nanos ^ (u64::from(std::process::id()) << 32))
    }

    /// Replaces `STABLE_STREAM` (tests use shorter streams).
    pub fn with_stable(mut self, stable: Duration) -> Self {
        self.stable = stable;
        self
    }

    pub fn failures(&self) -> u32 {
        self.failures
    }

    pub fn reset(&mut self) {
        self.failures = 0;
    }

    /// The delay before the next attempt, given how long the stream that
    /// just ended stayed open (`Duration::ZERO` when it never opened).
    pub fn after_stream(&mut self, open_for: Duration) -> Duration {
        if open_for >= self.stable {
            self.failures = 0;
        }
        self.failures = self.failures.saturating_add(1);
        let b = base(self.failures).as_secs_f64();
        Duration::from_secs_f64(b * (0.5 + 0.5 * self.rng.next_unit()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bases_double_from_one_second_to_the_cap() {
        let bases: Vec<u64> = (1..=8).map(|n| base(n).as_secs()).collect();
        assert_eq!(bases, [1, 2, 4, 8, 16, 32, 60, 60]);
        assert_eq!(base(1000), CAP);
    }

    #[test]
    fn delays_stay_within_half_and_full_base() {
        let mut backoff = Backoff::new(42);
        for n in 1..=200u32 {
            let delay = backoff.after_stream(Duration::ZERO);
            let b = base(n);
            assert!(delay >= b / 2 && delay <= b, "n={n} delay={delay:?}");
        }
        assert_eq!(backoff.failures(), 200);
    }

    #[test]
    fn jitter_spreads_the_delays() {
        let mut backoff = Backoff::new(7);
        let delays: Vec<Duration> = (0..50)
            .map(|_| {
                backoff.reset();
                backoff.after_stream(Duration::ZERO)
            })
            .collect();
        let min = delays.iter().min().unwrap();
        let max = delays.iter().max().unwrap();
        assert!(*max - *min > Duration::from_millis(200), "{min:?}..{max:?}");
    }

    #[test]
    fn a_stable_stream_or_a_reset_starts_over() {
        let mut backoff = Backoff::new(1);
        for _ in 0..5 {
            backoff.after_stream(Duration::from_secs(1));
        }
        assert_eq!(backoff.failures(), 5);
        assert!(backoff.after_stream(Duration::from_secs(60)) <= BASE);
        assert_eq!(backoff.failures(), 1);
        backoff.after_stream(Duration::from_secs(59));
        assert_eq!(backoff.failures(), 2);
        backoff.reset();
        assert!(backoff.after_stream(Duration::ZERO) <= BASE);
    }
}
