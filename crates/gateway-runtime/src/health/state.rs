//! Per-endpoint health state (spec §4.1). Pure: every transition takes
//! `now`, and jitter comes from an injected source, so tests drive it
//! without sleeping. Shared by `Arc` across generations; a `Mutex` guards
//! the state (held only for O(1) bookkeeping, never across I/O or
//! `.await`) and an atomic version tells selection views when to rebuild.

use std::sync::Mutex;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use gateway_config::{CompiledHealth, CompiledPassiveHealth};
use tokio::sync::oneshot;

use super::{Cause, PassiveOutcome, Reason, Transition};

/// Uniform random numbers in [0, 1) for jitter. Injected so tests choose
/// them.
pub trait Jitter: Send {
    fn unit(&mut self) -> f64;
}

/// SplitMix64, seeded from std's per-process random hash keys and the
/// clock. Jitter needs no stronger randomness and no new dependency.
pub struct SplitMix(u64);

impl SplitMix {
    pub fn new() -> Self {
        use std::hash::{BuildHasher, Hasher};
        let mut hasher = std::collections::hash_map::RandomState::new().build_hasher();
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_or(0, |d| d.as_nanos() as u64);
        hasher.write_u64(nanos);
        Self(hasher.finish())
    }
}

impl Default for SplitMix {
    fn default() -> Self {
        Self::new()
    }
}

impl Jitter for SplitMix {
    fn unit(&mut self) -> f64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^= z >> 31;
        (z >> 11) as f64 / (1u64 << 53) as f64
    }
}

/// `value × U[0.9, 1.1]`, rounded. `Jitter` is a public trait, so `unit` is
/// clamped to [0, 1] and a non-finite value counts as the midpoint.
fn jittered(value: u64, unit: f64) -> u64 {
    let unit = if unit.is_finite() {
        unit.clamp(0.0, 1.0)
    } else {
        0.5
    };
    (value as f64 * (0.9 + 0.2 * unit)).round() as u64
}

/// How selection may use an endpoint right now.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Admission {
    /// Normal traffic.
    Usable,
    /// Half-open with budget left and `active` healthy: one request may
    /// take a unit.
    HalfOpen,
    /// Unhealthy, ejected, or half-open without budget.
    Excluded,
}

/// What `/v1/status` and the gauge report (spec §7).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EndpointStatus {
    /// Usable: the gauge reports 1.
    Healthy,
    /// Passive half-open (budget or not), `active` healthy or absent.
    HalfOpen,
    /// Active unhealthy or passive ejected.
    Ejected,
}

/// What a request took when it was admitted, for `record_passive`: the
/// endpoint's state epoch and whether it took a half-open unit. An outcome
/// whose epoch is no longer the endpoint's current one belongs to an ended
/// period (ejected, half-open or recovered since) and is ignored.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Admitted {
    pub epoch: u64,
    pub half_open: bool,
}

impl Admitted {
    /// A request admitted to a healthy endpoint.
    pub fn normal(epoch: u64) -> Self {
        Self {
            epoch,
            half_open: false,
        }
    }

    /// A request that took a half-open unit of that period.
    pub fn half_open(epoch: u64) -> Self {
        Self {
            epoch,
            half_open: true,
        }
    }
}

/// One consistent read of an endpoint for selection.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EndpointView {
    pub admission: Admission,
    pub status: EndpointStatus,
    /// Last transition into unhealthy or ejected; orders the cap.
    pub ejected_at: Option<Instant>,
    /// When a passive ejection ends (the view must be rebuilt then).
    pub until: Option<Instant>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Passive {
    Healthy { failures: u32 },
    Ejected { until: Instant },
    HalfOpen { budget: u32 },
}

struct ActiveState {
    healthy: bool,
    /// Consecutive results that argue against the current state.
    streak: u32,
}

struct PassiveState {
    settings: CompiledPassiveHealth,
    mode: Passive,
    /// The ejection count `n` (spec §4.1).
    ejections: u32,
    recovered_at: Option<Instant>,
    /// Bumped at every passive transition: ejection, entry into half-open
    /// and recovery. A ticket carries the epoch it was admitted in, so an
    /// outcome from an ended period is ignored, only the first outcome of a
    /// half-open period decides, and a unit is only ever returned into the
    /// period it came from.
    epoch: u64,
}

struct Inner {
    active: Option<ActiveState>,
    passive: Option<PassiveState>,
    ejected_at: Option<Instant>,
    jitter: Box<dyn Jitter>,
}

/// The health state of one endpoint, shared by every generation whose
/// endpoint key matches (spec §6).
pub struct EndpointState {
    backend: String,
    endpoint: String,
    health: CompiledHealth,
    version: AtomicU64,
    /// Mirror of the passive epoch, written under `inner` at each change,
    /// so the request path reads it without the mutex (review m2).
    epoch: AtomicU64,
    inner: Mutex<Inner>,
    /// Closed when this state is dropped; the probe task waits on the
    /// receiver and ends at once (spec §3).
    _cancel: oneshot::Sender<()>,
    probe_cancel: Mutex<Option<oneshot::Receiver<()>>>,
}

impl EndpointState {
    /// A healthy endpoint (spec §1: a new endpoint starts healthy).
    pub fn new(
        backend: &str,
        endpoint: &str,
        health: CompiledHealth,
        jitter: Box<dyn Jitter>,
    ) -> Self {
        let (cancel, probe_cancel) = oneshot::channel();
        let inner = Inner {
            active: health.active.as_ref().map(|_| ActiveState {
                healthy: true,
                streak: 0,
            }),
            passive: health.passive.clone().map(|settings| PassiveState {
                settings,
                mode: Passive::Healthy { failures: 0 },
                ejections: 0,
                recovered_at: None,
                epoch: 0,
            }),
            ejected_at: None,
            jitter,
        };
        Self {
            backend: backend.to_string(),
            endpoint: endpoint.to_string(),
            health,
            version: AtomicU64::new(0),
            epoch: AtomicU64::new(0),
            inner: Mutex::new(inner),
            _cancel: cancel,
            probe_cancel: Mutex::new(Some(probe_cancel)),
        }
    }

    pub fn backend(&self) -> &str {
        &self.backend
    }

    /// The endpoint's `address` as written in the configuration.
    pub fn endpoint(&self) -> &str {
        &self.endpoint
    }

    pub fn health(&self) -> &CompiledHealth {
        &self.health
    }

    /// Changes whenever the admission of this endpoint may have changed.
    pub fn version(&self) -> u64 {
        self.version.load(Ordering::Acquire)
    }

    fn bump(&self) {
        self.version.fetch_add(1, Ordering::Release);
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// An ejection whose time is up becomes half-open (lazily, spec §4.1).
    fn refresh(&self, inner: &mut Inner, now: Instant) {
        if let Some(p) = inner.passive.as_mut()
            && let Passive::Ejected { until } = p.mode
            && now >= until
        {
            p.mode = Passive::HalfOpen {
                budget: p.settings.half_open_requests,
            };
            p.epoch += 1;
            self.publish_epoch(p.epoch);
            self.bump();
        }
    }

    pub fn view(&self, now: Instant) -> EndpointView {
        let mut guard = self.lock();
        let inner = &mut *guard;
        self.refresh(inner, now);
        let active_ok = inner.active.as_ref().is_none_or(|a| a.healthy);
        let mode = inner.passive.as_ref().map(|p| p.mode);
        let admission = match mode {
            None | Some(Passive::Healthy { .. }) if active_ok => Admission::Usable,
            Some(Passive::HalfOpen { budget }) if active_ok && budget > 0 => Admission::HalfOpen,
            _ => Admission::Excluded,
        };
        let status = match mode {
            _ if !active_ok => EndpointStatus::Ejected,
            Some(Passive::Ejected { .. }) => EndpointStatus::Ejected,
            Some(Passive::HalfOpen { .. }) => EndpointStatus::HalfOpen,
            _ => EndpointStatus::Healthy,
        };
        let until = match mode {
            Some(Passive::Ejected { until }) => Some(until),
            _ => None,
        };
        EndpointView {
            admission,
            status,
            ejected_at: inner.ejected_at,
            until,
        }
    }

    pub fn admission(&self, now: Instant) -> Admission {
        self.view(now).admission
    }

    pub fn status(&self, now: Instant) -> EndpointStatus {
        self.view(now).status
    }

    pub fn ejected_at(&self) -> Option<Instant> {
        self.lock().ejected_at
    }

    /// The current state epoch (0 without `passive`): what a request
    /// admitted now carries in its ticket. One atomic load, no lock: a
    /// transition racing with it gives the old or the new epoch, and either
    /// is judged by the epoch rule when the outcome is recorded.
    pub fn epoch(&self) -> u64 {
        self.epoch.load(Ordering::Acquire)
    }

    /// Mirrors a new passive epoch; called under `inner` after each change.
    fn publish_epoch(&self, epoch: u64) {
        self.epoch.store(epoch, Ordering::Release);
    }

    /// Takes one half-open unit; returns the period's epoch for the ticket.
    pub fn take_half_open(&self, now: Instant) -> Option<u64> {
        let mut guard = self.lock();
        let inner = &mut *guard;
        self.refresh(inner, now);
        let active_ok = inner.active.as_ref().is_none_or(|a| a.healthy);
        let p = inner.passive.as_mut()?;
        match &mut p.mode {
            Passive::HalfOpen { budget } if *budget > 0 && active_ok => {
                *budget -= 1;
                if *budget == 0 {
                    self.bump();
                }
                Some(p.epoch)
            }
            _ => None,
        }
    }

    /// Gives back a unit whose request ended with no outcome (spec §5).
    /// Ignored once that half-open period has been decided.
    pub fn return_half_open(&self, epoch: u64) {
        let mut guard = self.lock();
        if let Some(p) = guard.passive.as_mut()
            && p.epoch == epoch
            && let Passive::HalfOpen { budget } = &mut p.mode
        {
            if *budget == 0 {
                self.bump();
            }
            // Never above the configured budget, even for a double return.
            *budget = budget.saturating_add(1).min(p.settings.half_open_requests);
        }
    }

    /// One active probe result (spec §4.1 "Active").
    pub fn record_probe(&self, result: Result<(), Cause>, now: Instant) -> Option<Transition> {
        let settings = self.health.active.as_ref()?;
        let mut guard = self.lock();
        let inner = &mut *guard;
        let active = inner.active.as_mut()?;
        match (active.healthy, result) {
            (true, Ok(())) | (false, Err(_)) => {
                active.streak = 0;
                None
            }
            (true, Err(cause)) => {
                active.streak += 1;
                if active.streak < settings.unhealthy_threshold {
                    return None;
                }
                active.healthy = false;
                active.streak = 0;
                inner.ejected_at = Some(now);
                self.bump();
                Some(Transition::Ejected {
                    reason: Reason::Active,
                    cause,
                    ejection_ms: None,
                    ejections: None,
                })
            }
            (false, Ok(())) => {
                active.streak += 1;
                if active.streak < settings.healthy_threshold {
                    return None;
                }
                active.healthy = true;
                active.streak = 0;
                self.bump();
                Some(Transition::Recovered {
                    reason: Reason::Active,
                })
            }
        }
    }

    /// One real-traffic outcome (spec §4.1 "Passive"). `admitted` is what the
    /// request took when it was admitted; `None` stands for a request
    /// admitted to a healthy endpoint in the current period.
    pub fn record_passive(
        &self,
        outcome: PassiveOutcome,
        admitted: Option<Admitted>,
        now: Instant,
    ) -> Option<Transition> {
        let mut guard = self.lock();
        let inner = &mut *guard;
        self.refresh(inner, now);
        let p = inner.passive.as_mut()?;
        match (p.mode, admitted) {
            (Passive::Healthy { failures }, a)
                if a.is_none_or(|a| !a.half_open && a.epoch == p.epoch) =>
            {
                match outcome {
                    PassiveOutcome::Success => {
                        p.mode = Passive::Healthy { failures: 0 };
                        None
                    }
                    PassiveOutcome::Failure(cause) => {
                        let failures = failures + 1;
                        if failures < p.settings.consecutive_failures {
                            p.mode = Passive::Healthy { failures };
                            return None;
                        }
                        let max = Duration::from_millis(p.settings.max_ejection_ms);
                        if p.recovered_at
                            .is_none_or(|at| now.saturating_duration_since(at) >= max)
                        {
                            p.ejections = 0;
                        }
                        Some(self.eject(p, &mut inner.ejected_at, &mut *inner.jitter, cause, now))
                    }
                }
            }
            (Passive::HalfOpen { .. }, Some(a)) if a.half_open && a.epoch == p.epoch => {
                match outcome {
                    PassiveOutcome::Success => {
                        p.mode = Passive::Healthy { failures: 0 };
                        p.recovered_at = Some(now);
                        p.epoch += 1;
                        self.publish_epoch(p.epoch);
                        self.bump();
                        Some(Transition::Recovered {
                            reason: Reason::Passive,
                        })
                    }
                    PassiveOutcome::Failure(cause) => {
                        Some(self.eject(p, &mut inner.ejected_at, &mut *inner.jitter, cause, now))
                    }
                }
            }
            // Ejected, a decided half-open period, or a request admitted in
            // an earlier period: nothing to decide.
            _ => None,
        }
    }

    /// `n += 1`, `d = min(ejection_ms × 2^(n−1), max_ejection_ms)`,
    /// `until = now + min(round(d × U[0.9, 1.1]), max_ejection_ms)`.
    fn eject(
        &self,
        p: &mut PassiveState,
        ejected_at: &mut Option<Instant>,
        jitter: &mut dyn Jitter,
        cause: Cause,
        now: Instant,
    ) -> Transition {
        p.ejections = p.ejections.saturating_add(1);
        let factor = 2u64.saturating_pow(p.ejections - 1);
        let d = p
            .settings
            .ejection_ms
            .saturating_mul(factor)
            .min(p.settings.max_ejection_ms);
        let ms = jittered(d, jitter.unit()).min(p.settings.max_ejection_ms);
        p.mode = Passive::Ejected {
            until: now + Duration::from_millis(ms),
        };
        p.epoch += 1;
        self.publish_epoch(p.epoch);
        *ejected_at = Some(now);
        self.bump();
        Transition::Ejected {
            reason: Reason::Passive,
            cause,
            ejection_ms: Some(ms),
            ejections: Some(p.ejections),
        }
    }

    /// The probe task's cancel receiver; `None` once a task claimed it, so a
    /// state carried into several generations gets one task (spec §3).
    pub fn take_probe_cancel(&self) -> Option<oneshot::Receiver<()>> {
        self.probe_cancel
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take()
    }

    /// Gives a claimed receiver back, when its task ended while this state
    /// lives on, so a later registration starts a new task.
    pub fn return_probe_cancel(&self, cancel: oneshot::Receiver<()>) {
        *self.probe_cancel.lock().unwrap_or_else(|e| e.into_inner()) = Some(cancel);
    }
}

#[cfg(test)]
mod tests {
    use std::time::{Duration, Instant};

    use gateway_config::CompiledHealth;

    use super::*;
    use crate::health::testing::{Fixed, active, health, passive};
    use crate::health::{Cause, PassiveOutcome, Reason, Transition};

    const FAIL: PassiveOutcome = PassiveOutcome::Failure(Cause::Connect);
    const OK: PassiveOutcome = PassiveOutcome::Success;

    fn ms(n: u64) -> Duration {
        Duration::from_millis(n)
    }

    fn endpoint(h: CompiledHealth) -> EndpointState {
        EndpointState::new("api", "10.0.0.1:80", h, Fixed::mid())
    }

    /// Records one failure (from half-open when `half_open` is that unit's
    /// epoch) and returns the ejection time it caused.
    fn eject(e: &EndpointState, admitted: Option<Admitted>, now: Instant) -> u64 {
        match e.record_passive(FAIL, admitted, now) {
            Some(Transition::Ejected {
                ejection_ms: Some(ms),
                ..
            }) => ms,
            other => panic!("not a passive ejection: {other:?}"),
        }
    }

    #[test]
    fn a_new_endpoint_starts_healthy() {
        let e = endpoint(health(
            Some(active(1, 1)),
            Some(passive(1, 1_000, 10_000, 1)),
            100,
        ));
        assert_eq!(e.admission(Instant::now()), Admission::Usable);
        assert_eq!(e.status(Instant::now()), EndpointStatus::Healthy);
        assert_eq!(e.ejected_at(), None);
    }

    #[test]
    fn active_thresholds_in_both_directions() {
        let e = endpoint(health(Some(active(3, 2)), None, 100));
        let t0 = Instant::now();
        assert_eq!(e.record_probe(Err(Cause::Timeout), t0), None);
        assert_eq!(e.record_probe(Err(Cause::Timeout), t0), None);
        assert_eq!(e.admission(t0), Admission::Usable);
        assert_eq!(
            e.record_probe(Err(Cause::Timeout), t0),
            Some(Transition::Ejected {
                reason: Reason::Active,
                cause: Cause::Timeout,
                ejection_ms: None,
                ejections: None,
            })
        );
        assert_eq!(e.admission(t0), Admission::Excluded);
        assert_eq!(e.status(t0), EndpointStatus::Ejected);
        assert_eq!(e.ejected_at(), Some(t0));
        assert_eq!(e.record_probe(Ok(()), t0), None);
        assert_eq!(
            e.record_probe(Err(Cause::Connect), t0),
            None,
            "a failure resets the success streak"
        );
        assert_eq!(e.record_probe(Ok(()), t0), None);
        assert_eq!(
            e.record_probe(Ok(()), t0),
            Some(Transition::Recovered {
                reason: Reason::Active
            })
        );
        assert_eq!(e.admission(t0), Admission::Usable);
    }

    #[test]
    fn a_probe_success_resets_the_failure_streak() {
        let e = endpoint(health(Some(active(2, 1)), None, 100));
        let t0 = Instant::now();
        assert_eq!(e.record_probe(Err(Cause::Status), t0), None);
        assert_eq!(e.record_probe(Ok(()), t0), None);
        assert_eq!(e.record_probe(Err(Cause::Status), t0), None);
        assert!(e.record_probe(Err(Cause::Status), t0).is_some());
    }

    #[test]
    fn passive_ejects_at_exactly_consecutive_failures() {
        let e = endpoint(health(None, Some(passive(5, 30_000, 300_000, 1)), 100));
        let t0 = Instant::now();
        for _ in 0..4 {
            assert_eq!(e.record_passive(FAIL, None, t0), None);
        }
        assert_eq!(
            e.record_passive(OK, None, t0),
            None,
            "a success resets the count"
        );
        for _ in 0..4 {
            assert_eq!(e.record_passive(FAIL, None, t0), None);
        }
        assert_eq!(e.admission(t0), Admission::Usable);
        assert_eq!(
            e.record_passive(PassiveOutcome::Failure(Cause::Status5xx), None, t0),
            Some(Transition::Ejected {
                reason: Reason::Passive,
                cause: Cause::Status5xx,
                ejection_ms: Some(30_000),
                ejections: Some(1),
            })
        );
        assert_eq!(e.ejected_at(), Some(t0));
        assert_eq!(e.admission(t0 + ms(29_999)), Admission::Excluded);
        assert_eq!(e.admission(t0 + ms(30_000)), Admission::HalfOpen);
    }

    #[test]
    fn ejection_time_doubles_up_to_the_cap() {
        let e = endpoint(health(None, Some(passive(1, 30_000, 300_000, 1)), 100));
        let mut now = Instant::now();
        let mut times = vec![eject(&e, None, now)];
        for _ in 0..5 {
            now += ms(*times.last().unwrap());
            let epoch = e.take_half_open(now).expect("half-open at expiry");
            times.push(eject(&e, Some(Admitted::half_open(epoch)), now));
        }
        assert_eq!(times, [30_000, 60_000, 120_000, 240_000, 300_000, 300_000]);
    }

    #[test]
    fn jitter_stays_within_ten_percent_and_never_passes_the_cap() {
        for (unit, base, max, expected) in [
            (0.0, 30_000, 300_000, 27_000),
            (0.999_999, 30_000, 300_000, 33_000),
            (0.999_999, 300_000, 300_000, 300_000),
            (0.0, 300_000, 300_000, 270_000),
        ] {
            let e = EndpointState::new(
                "api",
                "10.0.0.1:80",
                health(None, Some(passive(1, base, max, 1)), 100),
                Fixed::new(&[unit]),
            );
            assert_eq!(
                eject(&e, None, Instant::now()),
                expected,
                "unit {unit}, base {base}"
            );
        }
    }

    #[test]
    fn the_ejection_count_resets_after_max_ejection_ms_healthy() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        assert_eq!(eject(&e, None, t0), 1_000);
        let t1 = t0 + ms(1_000);
        let epoch = e.take_half_open(t1).unwrap();
        assert_eq!(
            e.record_passive(OK, Some(Admitted::half_open(epoch)), t1),
            Some(Transition::Recovered {
                reason: Reason::Passive
            })
        );
        // Healthy for less than max_ejection_ms: the next ejection doubles.
        let t2 = t1 + ms(9_999);
        assert_eq!(eject(&e, None, t2), 2_000);
        let t3 = t2 + ms(2_000);
        let epoch = e.take_half_open(t3).unwrap();
        assert!(
            e.record_passive(OK, Some(Admitted::half_open(epoch)), t3)
                .is_some()
        );
        // Healthy for max_ejection_ms: n starts over.
        let t4 = t3 + ms(10_000);
        assert_eq!(
            e.record_passive(FAIL, None, t4),
            Some(Transition::Ejected {
                reason: Reason::Passive,
                cause: Cause::Connect,
                ejection_ms: Some(1_000),
                ejections: Some(1),
            })
        );
    }

    #[test]
    fn half_open_admits_exactly_half_open_requests() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 3)), 100));
        let t0 = Instant::now();
        eject(&e, None, t0);
        let t1 = t0 + ms(1_000);
        assert_eq!(e.admission(t1), Admission::HalfOpen);
        let units: Vec<_> = (0..4).map(|_| e.take_half_open(t1)).collect();
        assert!(units[..3].iter().all(Option::is_some));
        assert_eq!(units[3], None);
        assert_eq!(e.admission(t1), Admission::Excluded);
        assert_eq!(e.status(t1), EndpointStatus::HalfOpen);
    }

    #[test]
    fn the_first_half_open_outcome_decides_and_late_ones_are_ignored() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 2)), 100));
        let t0 = Instant::now();
        eject(&e, None, t0);
        let t1 = t0 + ms(1_000);
        let a = e.take_half_open(t1).unwrap();
        let b = e.take_half_open(t1).unwrap();
        assert!(
            e.record_passive(OK, Some(Admitted::half_open(a)), t1)
                .is_some()
        );
        assert_eq!(
            e.record_passive(FAIL, Some(Admitted::half_open(b)), t1),
            None,
            "decided already"
        );
        assert_eq!(e.admission(t1), Admission::Usable);

        // A failure decides the other way: ejected again with n + 1.
        assert_eq!(eject(&e, None, t1), 2_000);
        let t2 = t1 + ms(2_000);
        let a = e.take_half_open(t2).unwrap();
        let b = e.take_half_open(t2).unwrap();
        assert_eq!(eject(&e, Some(Admitted::half_open(a)), t2), 4_000);
        assert_eq!(
            e.record_passive(OK, Some(Admitted::half_open(b)), t2),
            None,
            "decided already"
        );
        assert_eq!(e.admission(t2), Admission::Excluded);
    }

    #[test]
    fn a_returned_half_open_unit_can_be_taken_again() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        eject(&e, None, t0);
        let t1 = t0 + ms(1_000);
        let unit = e.take_half_open(t1).unwrap();
        assert_eq!(e.take_half_open(t1), None);
        e.return_half_open(unit);
        assert_eq!(e.admission(t1), Admission::HalfOpen);
        let again = e.take_half_open(t1).unwrap();
        // A unit of an earlier half-open period is never returned into a later one.
        assert_eq!(eject(&e, Some(Admitted::half_open(again)), t1), 2_000);
        let t2 = t1 + ms(2_000);
        let fresh = e.take_half_open(t2).unwrap();
        e.return_half_open(unit);
        assert_eq!(e.take_half_open(t2), None);
        e.return_half_open(fresh);
        assert!(e.take_half_open(t2).is_some());
    }

    #[test]
    fn half_open_admission_requires_active_healthy() {
        let e = endpoint(health(
            Some(active(1, 1)),
            Some(passive(1, 1_000, 10_000, 1)),
            100,
        ));
        let t0 = Instant::now();
        eject(&e, None, t0);
        assert!(e.record_probe(Err(Cause::Connect), t0).is_some());
        let t1 = t0 + ms(1_000);
        assert_eq!(e.admission(t1), Admission::Excluded);
        assert_eq!(e.take_half_open(t1), None);
        assert_eq!(e.status(t1), EndpointStatus::Ejected);
        assert!(e.record_probe(Ok(()), t1).is_some());
        assert_eq!(e.admission(t1), Admission::HalfOpen);
    }

    #[test]
    fn outcomes_while_ejected_or_without_a_half_open_unit_are_ignored() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        eject(&e, None, t0);
        assert_eq!(e.record_passive(OK, None, t0), None);
        assert_eq!(e.admission(t0), Admission::Excluded);
        let t1 = t0 + ms(1_000);
        assert_eq!(
            e.record_passive(OK, None, t1),
            None,
            "only half-open units decide"
        );
        assert_eq!(e.admission(t1), Admission::HalfOpen);
    }

    #[test]
    fn flapping_never_exceeds_the_doubled_schedule() {
        let e = EndpointState::new(
            "api",
            "10.0.0.1:80",
            health(None, Some(passive(1, 1_000, 8_000, 1)), 100),
            Box::new(SplitMix::new()),
        );
        let mut now = Instant::now();
        for k in 1..=12u32 {
            let ejected = eject(&e, None, now);
            let schedule = (1_000u64 << (k - 1)).min(8_000);
            let low = (schedule as f64 * 0.9).round() as u64;
            let high = ((schedule as f64 * 1.1).round() as u64).min(8_000);
            assert!(
                (low..=high).contains(&ejected),
                "ejection {k}: {ejected} ms, schedule {schedule}"
            );
            // Recovers at expiry, then fails again half a second later.
            now += ms(ejected);
            let epoch = e.take_half_open(now).unwrap();
            assert!(
                e.record_passive(OK, Some(Admitted::half_open(epoch)), now)
                    .is_some()
            );
            now += ms(500);
        }
    }

    #[test]
    fn the_version_changes_when_admission_can_change() {
        let e = endpoint(health(None, Some(passive(2, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        let v0 = e.version();
        assert_eq!(e.record_passive(FAIL, None, t0), None);
        assert_eq!(
            e.version(),
            v0,
            "a failure below the threshold changes nothing visible"
        );
        assert!(e.record_passive(FAIL, None, t0).is_some());
        let v1 = e.version();
        assert!(v1 > v0);
        assert_eq!(e.admission(t0 + ms(1_000)), Admission::HalfOpen);
        let v2 = e.version();
        assert!(v2 > v1, "entering half-open is a change");
        assert!(e.take_half_open(t0 + ms(1_000)).is_some());
        assert!(e.version() > v2, "the last unit excludes the endpoint");
    }

    #[test]
    fn the_ejection_count_saturates_instead_of_overflowing() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        eject(&e, None, t0);
        let t1 = t0 + ms(10_000);
        let unit = e.take_half_open(t1).unwrap();
        e.lock().passive.as_mut().unwrap().ejections = u32::MAX;
        assert_eq!(
            eject(&e, Some(Admitted::half_open(unit)), t1),
            10_000,
            "capped at max_ejection_ms"
        );
        assert_eq!(e.lock().passive.as_ref().unwrap().ejections, u32::MAX);
    }

    #[test]
    fn a_returned_unit_never_lifts_the_budget_above_half_open_requests() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        eject(&e, None, t0);
        let t1 = t0 + ms(1_000);
        let unit = e.take_half_open(t1).unwrap();
        e.return_half_open(unit);
        e.return_half_open(unit);
        assert!(e.take_half_open(t1).is_some());
        assert_eq!(e.take_half_open(t1), None, "a double return adds no unit");
    }

    #[test]
    fn a_non_finite_or_out_of_range_jitter_value_is_clamped() {
        assert_eq!(jittered(1_000, f64::NAN), 1_000, "NaN counts as 0.5");
        assert_eq!(jittered(1_000, f64::INFINITY), 1_000);
        assert_eq!(jittered(1_000, f64::NEG_INFINITY), 1_000);
        assert_eq!(jittered(1_000, -3.0), 900);
        assert_eq!(jittered(1_000, 7.0), 1_100);
        let e = EndpointState::new(
            "api",
            "10.0.0.1:80",
            health(None, Some(passive(1, 1_000, 10_000, 1)), 100),
            Fixed::new(&[f64::NAN]),
        );
        assert_eq!(eject(&e, None, Instant::now()), 1_000);
    }

    #[test]
    fn the_epoch_advances_at_each_transition_and_only_then() {
        let e = endpoint(health(None, Some(passive(2, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        let e0 = e.epoch();
        assert_eq!(e.record_passive(FAIL, None, t0), None);
        assert_eq!(
            e.epoch(),
            e0,
            "a failure below the threshold is no transition"
        );
        eject(&e, None, t0);
        let e1 = e.epoch();
        assert!(e1 > e0, "ejection");
        let t1 = t0 + ms(1_000);
        assert_eq!(e.admission(t0 + ms(999)), Admission::Excluded);
        assert_eq!(e.epoch(), e1);
        let unit = e.take_half_open(t1).unwrap();
        let e2 = e.epoch();
        assert!(e2 > e1, "half-open");
        assert!(
            e.record_passive(OK, Some(Admitted::half_open(unit)), t1)
                .is_some()
        );
        assert!(e.epoch() > e2, "recovery");
    }

    #[test]
    fn an_outcome_from_an_earlier_epoch_is_ignored() {
        let e = endpoint(health(None, Some(passive(2, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        // Two requests admitted while healthy; two failures eject.
        let old = Admitted::normal(e.epoch());
        assert_eq!(e.record_passive(FAIL, Some(old), t0), None);
        assert!(e.record_passive(FAIL, Some(old), t0).is_some());
        let t1 = t0 + ms(1_000);
        let unit = e.take_half_open(t1).unwrap();
        assert!(
            e.record_passive(OK, Some(Admitted::half_open(unit)), t1)
                .is_some()
        );
        assert_eq!(e.admission(t1), Admission::Usable);
        // Slow requests of the earlier period report after the recovery.
        let v = e.version();
        assert_eq!(e.record_passive(FAIL, Some(old), t1), None);
        assert_eq!(e.record_passive(FAIL, Some(old), t1), None);
        assert_eq!(e.admission(t1), Admission::Usable, "not re-ejected");
        assert_eq!(e.version(), v);
        // They do not count towards the new period's streak either.
        let fresh = Admitted::normal(e.epoch());
        assert_eq!(e.record_passive(FAIL, Some(fresh), t1), None);
        assert_eq!(
            e.record_passive(OK, Some(old), t1),
            None,
            "no reset by a stale success"
        );
        assert!(
            e.record_passive(FAIL, Some(fresh), t1).is_some(),
            "the streak survived"
        );
    }

    #[test]
    fn the_epoch_is_read_without_the_endpoint_mutex() {
        let e = std::sync::Arc::new(endpoint(health(
            None,
            Some(passive(1, 1_000, 8_000, 1)),
            100,
        )));
        eject(&e, None, Instant::now());
        let expected = e.lock().passive.as_ref().unwrap().epoch;
        let held = e.lock();
        let (tx, rx) = std::sync::mpsc::channel();
        let reader = std::sync::Arc::clone(&e);
        std::thread::spawn(move || tx.send(reader.epoch()).unwrap());
        let read = rx.recv_timeout(Duration::from_secs(5));
        drop(held);
        assert_eq!(read, Ok(expected), "epoch() must not wait for the mutex");
    }

    #[test]
    fn split_mix_is_uniform_in_the_unit_interval() {
        let mut g = SplitMix::new();
        let draws: Vec<f64> = (0..10_000).map(|_| g.unit()).collect();
        assert!(draws.iter().all(|u| (0.0..1.0).contains(u)));
        let mean = draws.iter().sum::<f64>() / draws.len() as f64;
        assert!((0.47..0.53).contains(&mean), "{mean}");
    }

    #[test]
    fn the_probe_cancel_receiver_is_taken_once_and_fires_on_drop() {
        let e = endpoint(health(Some(active(1, 1)), None, 100));
        let mut cancel = e.take_probe_cancel().expect("first claim");
        assert!(e.take_probe_cancel().is_none(), "one probe task per state");
        assert!(cancel.try_recv().is_err());
        drop(e);
        assert!(matches!(
            cancel.try_recv(),
            Err(tokio::sync::oneshot::error::TryRecvError::Closed)
        ));
    }

    #[test]
    fn a_returned_probe_cancel_receiver_can_be_claimed_again() {
        let e = endpoint(health(Some(active(1, 1)), None, 100));
        let cancel = e.take_probe_cancel().expect("first claim");
        e.return_probe_cancel(cancel);
        let mut cancel = e.take_probe_cancel().expect("claimed again");
        assert!(e.take_probe_cancel().is_none());
        drop(e);
        assert!(matches!(
            cancel.try_recv(),
            Err(tokio::sync::oneshot::error::TryRecvError::Closed)
        ));
    }
}
