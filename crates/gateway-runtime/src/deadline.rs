//! Total request deadline (`timeouts.total_ms`, route `total_timeout_ms`).
//!
//! Best effort on Pingora 0.9.1: the deadline shortens the connect, upstream
//! read and downstream write timeouts and is checked before the response head
//! and before every body chunk. The upstream read timeout is fixed before the
//! request is sent, so a stall after the first response chunk can overshoot
//! the deadline by up to that timeout.

use std::time::{Duration, Instant};

use pingora::{Error, ErrorType, Result};

/// Gateway error code (and Pingora custom error) for an expired deadline.
pub const DEADLINE_EXCEEDED: &str = "deadline_exceeded";

/// The deadline of one request; `None` means no deadline applies.
#[derive(Debug, Default)]
pub struct Deadline {
    at: Option<Instant>,
}

impl Deadline {
    /// No deadline: `check` always passes.
    pub fn none() -> Self {
        Self { at: None }
    }

    /// A deadline `total_ms` after `started`; 0 means none.
    pub fn start(started: Instant, total_ms: u64) -> Self {
        Self {
            at: (total_ms > 0).then(|| started + Duration::from_millis(total_ms)),
        }
    }

    pub fn is_set(&self) -> bool {
        self.at.is_some()
    }

    pub fn expired(&self) -> bool {
        self.at.is_some_and(|at| Instant::now() >= at)
    }

    /// `timeout`, shortened to the time left (at least 1 ms, so a timeout
    /// fires instead of meaning "none").
    pub fn cap(&self, timeout: Duration) -> Duration {
        match self.at {
            Some(at) => timeout
                .min(at.saturating_duration_since(Instant::now()))
                .max(Duration::from_millis(1)),
            None => timeout,
        }
    }

    /// The time left, `None` when no deadline applies; zero once it passed.
    pub fn remaining(&self) -> Option<Duration> {
        self.at
            .map(|at| at.saturating_duration_since(Instant::now()))
    }

    /// Waits for `work`, but not past the deadline: `None` when the deadline
    /// came first (the work is dropped, which is all the caller owes anyone
    /// sharing it), and the work's own result when it finished in time. With
    /// no deadline it simply waits.
    pub async fn bound<F: std::future::Future>(&self, work: F) -> Option<F::Output> {
        match self.remaining() {
            Some(left) => tokio::time::timeout(left, work).await.ok(),
            None => Some(work.await),
        }
    }

    /// Called before the response head and before each body chunk.
    pub fn check(&self) -> Result<()> {
        if self.expired() {
            return Error::e_explain(
                ErrorType::Custom(DEADLINE_EXCEEDED),
                "total request deadline exceeded",
            );
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn zero_means_no_deadline() {
        let d = Deadline::start(Instant::now(), 0);
        assert!(!d.is_set());
        assert!(d.check().is_ok());
        assert_eq!(d.cap(Duration::from_secs(5)), Duration::from_secs(5));
    }

    #[test]
    fn cap_shortens_to_the_time_left() {
        let d = Deadline::start(Instant::now(), 200);
        assert!(d.cap(Duration::from_secs(5)) <= Duration::from_millis(200));
        assert_eq!(d.cap(Duration::from_millis(10)), Duration::from_millis(10));
    }

    #[test]
    fn an_expired_deadline_fails_the_check_with_its_code() {
        let d = Deadline::start(Instant::now() - Duration::from_secs(1), 100);
        assert!(d.expired());
        let e = d.check().unwrap_err();
        assert_eq!(e.etype(), &ErrorType::Custom(DEADLINE_EXCEEDED));
        assert_eq!(d.cap(Duration::from_secs(5)), Duration::from_millis(1));
    }

    #[tokio::test(start_paused = true)]
    async fn bound_gives_up_at_the_deadline_and_waits_without_one() {
        let slow = || tokio::time::sleep(Duration::from_secs(5));
        let d = Deadline::start(Instant::now(), 1000);
        let before = tokio::time::Instant::now();
        assert!(d.bound(slow()).await.is_none());
        assert!(before.elapsed() < Duration::from_secs(2));
        let quick = Deadline::start(Instant::now(), 60_000);
        assert_eq!(quick.bound(async { 7 }).await, Some(7));
        let before = tokio::time::Instant::now();
        assert!(Deadline::none().bound(slow()).await.is_some());
        assert!(before.elapsed() >= Duration::from_secs(5));
        let past = Instant::now() - Duration::from_secs(5);
        assert!(Deadline::start(past, 1000).bound(slow()).await.is_none());
    }

    #[test]
    fn remaining_is_none_without_a_deadline_and_counts_down_with_one() {
        assert_eq!(Deadline::none().remaining(), None);
        assert_eq!(Deadline::start(Instant::now(), 0).remaining(), None);
        let left = Deadline::start(Instant::now(), 1000).remaining().unwrap();
        assert!(left <= Duration::from_millis(1000) && left > Duration::from_millis(500));
        let past = Instant::now() - Duration::from_secs(5);
        assert_eq!(
            Deadline::start(past, 1000).remaining(),
            Some(Duration::ZERO)
        );
    }
}
