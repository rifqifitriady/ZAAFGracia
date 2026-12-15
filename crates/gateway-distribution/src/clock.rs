//! Time for staleness and the cache (C3 spec §10.6): wall time for what is
//! persisted, monotonic time for deadlines inside the process. Injectable,
//! so unit tests move time without waiting; `gatewayd` has no test-clock
//! hook and always uses `SystemClock`.

use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub trait Clock: Send + Sync + 'static {
    /// Milliseconds on this clock's monotonic axis; never decreases.
    fn mono_ms(&self) -> i64;
    /// Unix time in milliseconds.
    fn wall_ms(&self) -> i64;
    /// The `Instant` at `mono_ms` on this axis, for the serve gate. A time
    /// before the axis' origin maps to the origin, which is also past.
    fn instant_at(&self, mono_ms: i64) -> Instant;
}

/// Converts a point on an axis that starts at `origin`.
fn instant_from(origin: Instant, mono_ms: i64) -> Instant {
    if mono_ms <= 0 {
        return origin;
    }
    origin
        .checked_add(Duration::from_millis(mono_ms as u64))
        .unwrap_or(origin + Duration::from_secs(86_400 * 365 * 100))
}

/// The process clock: `Instant` since the first use, and `SystemTime`.
pub struct SystemClock;

static ORIGIN: OnceLock<Instant> = OnceLock::new();

fn origin() -> Instant {
    *ORIGIN.get_or_init(Instant::now)
}

impl SystemClock {
    pub fn shared() -> Arc<dyn Clock> {
        Arc::new(SystemClock)
    }
}

impl Clock for SystemClock {
    fn mono_ms(&self) -> i64 {
        origin().elapsed().as_millis() as i64
    }

    fn wall_ms(&self) -> i64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as i64)
            .unwrap_or(0)
    }

    fn instant_at(&self, mono_ms: i64) -> Instant {
        instant_from(origin(), mono_ms)
    }
}

/// A clock tests move by hand. Both axes advance together.
pub struct TestClock {
    origin: Instant,
    mono: AtomicI64,
    wall: AtomicI64,
}

impl TestClock {
    /// Monotonic time 0 at wall time `wall_ms`.
    pub fn new(wall_ms: i64) -> Arc<Self> {
        Arc::new(Self {
            origin: Instant::now(),
            mono: AtomicI64::new(0),
            wall: AtomicI64::new(wall_ms),
        })
    }

    pub fn advance(&self, by: Duration) {
        let ms = by.as_millis() as i64;
        self.mono.fetch_add(ms, Ordering::SeqCst);
        self.wall.fetch_add(ms, Ordering::SeqCst);
    }

    /// The `Instant` of "now" on this clock.
    pub fn now(&self) -> Instant {
        self.instant_at(self.mono_ms())
    }
}

impl Clock for TestClock {
    fn mono_ms(&self) -> i64 {
        self.mono.load(Ordering::SeqCst)
    }

    fn wall_ms(&self) -> i64 {
        self.wall.load(Ordering::SeqCst)
    }

    fn instant_at(&self, mono_ms: i64) -> Instant {
        instant_from(self.origin, mono_ms)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_test_clock_moves_both_axes_and_maps_instants() {
        let clock = TestClock::new(1_000_000);
        assert_eq!((clock.mono_ms(), clock.wall_ms()), (0, 1_000_000));
        let before = clock.now();
        clock.advance(Duration::from_millis(1500));
        assert_eq!((clock.mono_ms(), clock.wall_ms()), (1500, 1_001_500));
        assert_eq!(clock.now() - before, Duration::from_millis(1500));
        assert_eq!(clock.instant_at(-5_000), clock.instant_at(0));
    }

    #[test]
    fn the_system_clock_is_monotonic_and_near_the_wall() {
        let clock = SystemClock;
        let a = clock.mono_ms();
        let b = clock.mono_ms();
        assert!(b >= a);
        assert!(clock.wall_ms() > 1_700_000_000_000);
        assert!(clock.instant_at(clock.mono_ms()) <= Instant::now());
    }
}
