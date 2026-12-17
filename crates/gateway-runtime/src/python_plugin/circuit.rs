//! The per-server circuit breaker (spec §9.5) and the reconnect backoff
//! (§11.4). The clock is injected so the tests need no sleeping.

use std::collections::hash_map::RandomState;
use std::hash::BuildHasher;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

/// Circuit state; the numbers are the `gatewayd_plugin_circuit_state` gauge.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum State {
    Closed,
    HalfOpen,
    Open,
}

impl State {
    pub fn gauge(self) -> f64 {
        match self {
            State::Closed => 0.0,
            State::HalfOpen => 1.0,
            State::Open => 2.0,
        }
    }

    /// The `/v1/status` spelling.
    pub fn as_str(self) -> &'static str {
        match self {
            State::Closed => "closed",
            State::HalfOpen => "half_open",
            State::Open => "open",
        }
    }
}

/// A state change worth one event line.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Change {
    Opened,
    Closed,
}

/// Consecutive-failure breaker. Calls are allowed only while closed: while
/// open or half-open they fail at once, and the background `Describe` probe
/// (D12) alone decides when to close again.
#[derive(Debug)]
pub struct Circuit {
    threshold: u32,
    open_for: Duration,
    state: State,
    failures: u32,
    opened_at: Option<Instant>,
    probing: bool,
}

impl Circuit {
    pub fn new(failure_threshold: u32, open_ms: u32) -> Self {
        Self {
            threshold: failure_threshold.max(1),
            open_for: Duration::from_millis(u64::from(open_ms)),
            state: State::Closed,
            failures: 0,
            opened_at: None,
            probing: false,
        }
    }

    /// The current state. Past `open_ms` the circuit still reports `Open`
    /// until `probe_due` is polled and moves it to half-open.
    pub fn state(&self) -> State {
        self.state
    }

    pub fn allows(&self) -> bool {
        self.state == State::Closed
    }

    /// A call that succeeded. Only a successful call reaches here: a refused,
    /// overloaded or invalid-output call neither counts nor resets, and
    /// nothing is reported for a local refusal, a panicked or a cancelled
    /// task. Resets the consecutive failure count while the circuit is closed.
    pub fn record_success(&mut self) {
        if self.state == State::Closed {
            self.failures = 0;
        }
    }

    /// A counted failure. Opens the circuit at the threshold.
    pub fn record_failure(&mut self, now: Instant) -> Option<Change> {
        if self.state != State::Closed {
            return None;
        }
        self.failures += 1;
        if self.failures < self.threshold {
            return None;
        }
        self.state = State::Open;
        self.opened_at = Some(now);
        self.failures = 0;
        Some(Change::Opened)
    }

    /// True once per half-open period: the caller must run a probe and report
    /// it with `probe_result`.
    pub fn probe_due(&mut self, now: Instant) -> bool {
        if self.state == State::Open
            && self
                .opened_at
                .is_some_and(|at| now.saturating_duration_since(at) >= self.open_for)
        {
            self.state = State::HalfOpen;
        }
        if self.state == State::HalfOpen && !self.probing {
            self.probing = true;
            return true;
        }
        false
    }

    /// The outcome of the probe `probe_due` asked for.
    pub fn probe_result(&mut self, ok: bool, now: Instant) -> Option<Change> {
        if self.state != State::HalfOpen {
            return None;
        }
        self.probing = false;
        if ok {
            self.state = State::Closed;
            self.failures = 0;
            self.opened_at = None;
            Some(Change::Closed)
        } else {
            self.state = State::Open;
            self.opened_at = Some(now);
            None
        }
    }
}

const BACKOFF_FIRST_MS: u64 = 100;
const BACKOFF_MAX_MS: u64 = 5000;

/// Reconnect delays: 100 ms doubling to 5 s, each taken between half and all
/// of the step so servers that restart together do not reconnect in lockstep.
#[derive(Debug)]
pub struct Backoff {
    step_ms: u64,
}

impl Backoff {
    pub fn new() -> Self {
        Self {
            step_ms: BACKOFF_FIRST_MS,
        }
    }

    /// The delay before the next attempt; `unit` in `[0, 1]` is the jitter.
    pub fn next(&mut self, unit: f64) -> Duration {
        let step = self.step_ms;
        self.step_ms = (step * 2).min(BACKOFF_MAX_MS);
        let half = step as f64 / 2.0;
        Duration::from_millis((half + half * unit.clamp(0.0, 1.0)) as u64)
    }

    /// Called after a connection stayed up for 10 s.
    pub fn reset(&mut self) {
        self.step_ms = BACKOFF_FIRST_MS;
    }
}

impl Default for Backoff {
    fn default() -> Self {
        Self::new()
    }
}

/// A pseudo-random number in `[0, 1)` for the backoff jitter.
pub fn jitter_unit() -> f64 {
    static N: AtomicU64 = AtomicU64::new(0);
    let n = N.fetch_add(1, Ordering::Relaxed);
    (RandomState::new().hash_one(n) % 10_000) as f64 / 10_000.0
}

#[cfg(test)]
mod tests {
    use super::*;

    fn at(base: Instant, ms: u64) -> Instant {
        base + Duration::from_millis(ms)
    }

    #[test]
    fn it_opens_after_the_threshold_of_consecutive_failures() {
        let t0 = Instant::now();
        let mut c = Circuit::new(3, 1000);
        assert_eq!(c.record_failure(at(t0, 1)), None);
        assert_eq!(c.record_failure(at(t0, 2)), None);
        assert_eq!(c.record_failure(at(t0, 3)), Some(Change::Opened));
        assert_eq!(c.state(), State::Open);
        assert!(!c.allows());
        // Further failures while open change nothing and report nothing.
        assert_eq!(c.record_failure(at(t0, 4)), None);
    }

    #[test]
    fn a_success_resets_the_consecutive_count() {
        let t0 = Instant::now();
        let mut c = Circuit::new(3, 1000);
        c.record_failure(at(t0, 1));
        c.record_failure(at(t0, 2));
        c.record_success();
        assert_eq!(c.record_failure(at(t0, 3)), None);
        assert_eq!(c.record_failure(at(t0, 4)), None);
        assert_eq!(c.state(), State::Closed);
    }

    #[test]
    fn it_stays_open_for_open_ms_then_asks_for_one_probe() {
        let t0 = Instant::now();
        let mut c = Circuit::new(1, 1000);
        assert_eq!(c.record_failure(t0), Some(Change::Opened));
        assert!(!c.probe_due(at(t0, 999)));
        assert_eq!(c.state(), State::Open);
        assert!(c.probe_due(at(t0, 1000)));
        assert_eq!(c.state(), State::HalfOpen);
        assert!(!c.allows());
        // One probe at a time.
        assert!(!c.probe_due(at(t0, 1100)));
    }

    #[test]
    fn a_successful_probe_closes_and_a_failed_one_reopens_for_another_open_ms() {
        let t0 = Instant::now();
        let mut c = Circuit::new(1, 1000);
        c.record_failure(t0);
        assert!(c.probe_due(at(t0, 1000)));
        // A failed probe re-opens silently (no second `Opened`).
        assert_eq!(c.probe_result(false, at(t0, 1050)), None);
        assert_eq!(c.state(), State::Open);
        assert!(!c.probe_due(at(t0, 2000)));
        assert!(c.probe_due(at(t0, 2050)));
        assert_eq!(c.probe_result(true, at(t0, 2060)), Some(Change::Closed));
        assert_eq!(c.state(), State::Closed);
        assert!(c.allows());
        // The count starts again from zero.
        assert_eq!(c.record_failure(at(t0, 2100)), Some(Change::Opened));
    }

    #[test]
    fn probe_results_outside_half_open_are_ignored() {
        let mut c = Circuit::new(1, 1000);
        assert_eq!(c.probe_result(true, Instant::now()), None);
        assert_eq!(c.state(), State::Closed);
    }

    #[test]
    fn states_have_a_gauge_value_and_a_status_name() {
        assert_eq!(
            [State::Closed, State::HalfOpen, State::Open].map(State::gauge),
            [0.0, 1.0, 2.0]
        );
        assert_eq!(
            [State::Closed, State::HalfOpen, State::Open].map(State::as_str),
            ["closed", "half_open", "open"]
        );
    }

    #[test]
    fn the_backoff_doubles_from_100_ms_to_5_s_and_resets() {
        let mut b = Backoff::new();
        let steps: Vec<u64> = (0..8).map(|_| b.next(1.0).as_millis() as u64).collect();
        assert_eq!(steps, [100, 200, 400, 800, 1600, 3200, 5000, 5000]);
        b.reset();
        assert_eq!(b.next(1.0), Duration::from_millis(100));
    }

    #[test]
    fn the_jitter_takes_between_half_and_all_of_the_step() {
        assert_eq!(Backoff::new().next(0.0), Duration::from_millis(50));
        assert_eq!(Backoff::new().next(0.5), Duration::from_millis(75));
        let unit = jitter_unit();
        assert!((0.0..=1.0).contains(&unit));
    }
}
