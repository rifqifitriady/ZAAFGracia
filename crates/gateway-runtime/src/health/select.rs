//! Endpoint selection for one backend with `health` (spec §4.2, §4.3).
//! The view (usable endpoints with their own `WeightedCursor`, half-open
//! candidates) is cached in an `ArcSwap` and rebuilt under a per-backend
//! mutex when a member's version changed or an ejection expired. With
//! nothing changing, a pick reads the view through an `arc_swap` guard (no
//! reference count change), loads one version per endpoint and, on a
//! passive backend, the chosen endpoint's epoch (one atomic load, no lock);
//! the view's `WeightedCursor` adds one `fetch_add`.

use std::sync::{Arc, Mutex};
use std::time::Instant;

use arc_swap::{ArcSwap, Guard};
use gateway_config::CompiledHealth;

use super::state::{Admission, Admitted, EndpointState, EndpointStatus};
use super::{PassiveOutcome, Transition};
use crate::weighted::WeightedCursor;

/// The endpoints of one backend with `health` in one generation.
pub struct HealthSelector {
    states: Vec<Arc<EndpointState>>,
    weights: Vec<u64>,
    max_ejected_percent: u8,
    /// The backend has `passive`: requests record their outcome.
    passive: bool,
    view: ArcSwap<View>,
    rebuild: Mutex<()>,
}

struct View {
    versions: Vec<u64>,
    /// The earliest end of a member's ejection: the view is stale from then
    /// (half-open is entered lazily, spec §4.1).
    recheck_at: Option<Instant>,
    /// Endpoints given normal traffic and whether their outcomes are
    /// recorded (`false` for one returned only by the cap).
    usable: Vec<(usize, bool)>,
    cursor: Option<WeightedCursor>,
    /// Half-open endpoints with budget left, lowest index first.
    half_open: Vec<usize>,
}

/// The endpoint chosen for one request.
#[derive(Debug)]
pub struct Chosen {
    pub index: usize,
    /// `Some` when the backend has `passive` and the endpoint's outcome is
    /// recorded.
    pub ticket: Option<HealthTicket>,
}

/// Counts for `/v1/status` (spec §7). `healthy + half_open + ejected ==
/// endpoints`; `excluded` is how many get no traffic after the cap.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct BackendHealthStatus {
    pub endpoints: usize,
    pub healthy: usize,
    pub half_open: usize,
    pub ejected: usize,
    pub excluded: usize,
}

fn cap(endpoints: usize, max_ejected_percent: u8) -> usize {
    endpoints * usize::from(max_ejected_percent) / 100
}

fn build(
    states: &[Arc<EndpointState>],
    weights: &[u64],
    max_ejected_percent: u8,
    now: Instant,
) -> View {
    let mut versions = Vec::with_capacity(states.len());
    let mut recheck_at: Option<Instant> = None;
    let mut usable = Vec::with_capacity(states.len());
    let mut half_open = Vec::new();
    let mut excluded: Vec<(Instant, usize)> = Vec::new();
    for (i, state) in states.iter().enumerate() {
        // Version before the read: a change racing with this build makes
        // the view stale next time instead of being lost.
        versions.push(state.version());
        let view = state.view(now);
        if let Some(until) = view.until {
            recheck_at = Some(recheck_at.map_or(until, |at| at.min(until)));
        }
        match view.admission {
            Admission::Usable => usable.push((i, true)),
            Admission::HalfOpen => half_open.push(i),
            Admission::Excluded => excluded.push((view.ejected_at.unwrap_or(now), i)),
        }
    }
    let cap = cap(states.len(), max_ejected_percent);
    if excluded.len() > cap {
        // Oldest `ejected_at` first, ties by lowest index (spec §4.3).
        excluded.sort_unstable();
        let back = excluded.len() - cap;
        usable.extend(excluded[..back].iter().map(|&(_, i)| (i, false)));
        usable.sort_unstable_by_key(|&(i, _)| i);
    }
    let cursor =
        (!usable.is_empty()).then(|| WeightedCursor::new(usable.iter().map(|&(i, _)| weights[i])));
    View {
        versions,
        recheck_at,
        usable,
        cursor,
        half_open,
    }
}

impl HealthSelector {
    pub fn new(
        states: Vec<Arc<EndpointState>>,
        weights: Vec<u64>,
        health: &CompiledHealth,
    ) -> Self {
        assert_eq!(states.len(), weights.len(), "one weight per endpoint");
        let view = build(
            &states,
            &weights,
            health.max_ejected_percent,
            Instant::now(),
        );
        Self {
            states,
            weights,
            max_ejected_percent: health.max_ejected_percent,
            passive: health.passive.is_some(),
            view: ArcSwap::from_pointee(view),
            rebuild: Mutex::new(()),
        }
    }

    pub fn states(&self) -> &[Arc<EndpointState>] {
        &self.states
    }

    fn fresh(&self, view: &View, now: Instant) -> bool {
        view.recheck_at.is_none_or(|at| now < at)
            && self
                .states
                .iter()
                .zip(&view.versions)
                .all(|(state, version)| state.version() == *version)
    }

    fn current(&self, now: Instant) -> Guard<Arc<View>> {
        let view = self.view.load();
        if self.fresh(&view, now) {
            return view;
        }
        drop(view);
        let _rebuilding = self.rebuild.lock().unwrap_or_else(|e| e.into_inner());
        let view = self.view.load();
        if self.fresh(&view, now) {
            return view;
        }
        drop(view);
        // The rotation restarts at each rebuild, as at a reload.
        self.view.store(Arc::new(build(
            &self.states,
            &self.weights,
            self.max_ejected_percent,
            now,
        )));
        // Only rebuilders store, and they hold `rebuild`: this is the view
        // just built.
        self.view.load()
    }

    /// Whether `pick(now)` would find an endpoint, without taking a
    /// half-open unit or moving a rotation: the view has a usable endpoint
    /// or a half-open one with budget. The route uses it to build the set
    /// of backends it may fall back to (spec §4.2 step 4). A unit taken by
    /// another request in between can still make `pick` return `None`.
    pub fn available(&self, now: Instant) -> bool {
        let view = self.current(now);
        view.cursor.is_some() || !view.half_open.is_empty()
    }

    /// Spec §4.2 steps 1 to 3: a half-open endpoint with budget (lowest
    /// index) first, else weighted round-robin over the usable endpoints.
    /// `None`: nothing usable or admittable, the route skips this backend.
    pub fn pick(&self, now: Instant) -> Option<Chosen> {
        let view = self.current(now);
        for &i in &view.half_open {
            if let Some(epoch) = self.states[i].take_half_open(now) {
                return Some(Chosen {
                    index: i,
                    ticket: Some(HealthTicket::new(
                        &self.states[i],
                        Admitted::half_open(epoch),
                    )),
                });
            }
        }
        let cursor = view.cursor.as_ref()?;
        let (index, recorded) = view.usable[cursor.next_index()];
        let ticket = (self.passive && recorded).then(|| {
            let state = &self.states[index];
            HealthTicket::new(state, Admitted::normal(state.epoch()))
        });
        Some(Chosen { index, ticket })
    }

    pub fn status(&self, now: Instant) -> BackendHealthStatus {
        let mut status = BackendHealthStatus {
            endpoints: self.states.len(),
            ..BackendHealthStatus::default()
        };
        let mut excluded = 0;
        for state in &self.states {
            let view = state.view(now);
            match view.status {
                EndpointStatus::Healthy => status.healthy += 1,
                EndpointStatus::HalfOpen => status.half_open += 1,
                EndpointStatus::Ejected => status.ejected += 1,
            }
            if view.admission == Admission::Excluded {
                excluded += 1;
            }
        }
        status.excluded = excluded.min(cap(self.states.len(), self.max_ejected_percent));
        status
    }

    /// `(endpoint address, 1.0 when usable else 0.0)` in configuration
    /// order. Endpoints written with the same address share one row (one
    /// label set) whose value is the number of usable ones among them.
    pub fn gauge(&self, now: Instant) -> Vec<(String, f64)> {
        let mut rows: Vec<(String, f64)> = Vec::with_capacity(self.states.len());
        for state in &self.states {
            let value = if state.status(now) == EndpointStatus::Healthy {
                1.0
            } else {
                0.0
            };
            match rows
                .iter_mut()
                .find(|(endpoint, _)| endpoint == state.endpoint())
            {
                Some(row) => row.1 += value,
                None => rows.push((state.endpoint().to_string(), value)),
            }
        }
        rows
    }
}

/// The passive-health bookkeeping of one request (spec §5): which endpoint,
/// the state epoch it was admitted in and the half-open unit it took, if
/// any. An outcome from an epoch the endpoint has left (ejected, half-open
/// or recovered since) is ignored. Recording consumes the ticket; dropping
/// it without an outcome returns the unit.
pub struct HealthTicket {
    state: Arc<EndpointState>,
    admitted: Admitted,
    recorded: bool,
}

impl HealthTicket {
    fn new(state: &Arc<EndpointState>, admitted: Admitted) -> Self {
        Self {
            state: Arc::clone(state),
            admitted,
            recorded: false,
        }
    }

    /// True when the request took a half-open unit.
    pub fn is_half_open(&self) -> bool {
        self.admitted.half_open
    }

    /// Records the request's final outcome; returns the endpoint and its
    /// transition when the outcome changed its usability.
    pub fn record(
        mut self,
        outcome: PassiveOutcome,
        now: Instant,
    ) -> Option<(Arc<EndpointState>, Transition)> {
        self.recorded = true;
        let transition = self
            .state
            .record_passive(outcome, Some(self.admitted), now)?;
        Some((Arc::clone(&self.state), transition))
    }
}

impl Drop for HealthTicket {
    fn drop(&mut self) {
        if !self.recorded && self.admitted.half_open {
            self.state.return_half_open(self.admitted.epoch);
        }
    }
}

impl std::fmt::Debug for HealthTicket {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("HealthTicket")
            .field("endpoint", &self.state.endpoint())
            .field("epoch", &self.admitted.epoch)
            .field("half_open", &self.admitted.half_open)
            .finish()
    }
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::*;
    use crate::health::testing::{Fixed, active, health, passive};
    use crate::health::{Cause, PassiveOutcome};

    const FAIL: PassiveOutcome = PassiveOutcome::Failure(Cause::Connect);

    fn selector_with(weights: &[u64], h: CompiledHealth) -> HealthSelector {
        let states = (0..weights.len())
            .map(|i| {
                Arc::new(EndpointState::new(
                    "api",
                    &format!("10.0.0.{i}:80"),
                    h.clone(),
                    Fixed::mid(),
                ))
            })
            .collect();
        HealthSelector::new(states, weights.to_vec(), &h)
    }

    /// Passive health that ejects at the first failure for a minute.
    fn selector(weights: &[u64], max_ejected_percent: u8) -> HealthSelector {
        selector_with(
            weights,
            health(
                None,
                Some(passive(1, 60_000, 300_000, 1)),
                max_ejected_percent,
            ),
        )
    }

    fn eject(s: &HealthSelector, i: usize, at: Instant) {
        assert!(s.states()[i].record_passive(FAIL, None, at).is_some());
    }

    fn picks(s: &HealthSelector, n: usize, now: Instant) -> Vec<usize> {
        (0..n)
            .map(|_| s.pick(now).expect("an endpoint").index)
            .collect()
    }

    fn distinct(mut v: Vec<usize>) -> Vec<usize> {
        v.sort_unstable();
        v.dedup();
        v
    }

    #[test]
    fn without_exclusions_traffic_follows_the_weights() {
        let s = selector(&[3, 1], 100);
        let now = Instant::now();
        assert_eq!(picks(&s, 8, now), [0, 0, 0, 1, 0, 0, 0, 1]);
        assert!(
            s.pick(now).unwrap().ticket.is_some(),
            "passive health records outcomes"
        );
    }

    #[test]
    fn an_ejected_endpoint_gets_no_traffic_until_its_half_open_request_succeeds() {
        let s = selector(&[1, 1, 1], 100);
        let now = Instant::now();
        eject(&s, 1, now);
        assert!(!picks(&s, 9, now).contains(&1));
        let later = now + Duration::from_secs(60);
        let probe = s.pick(later).unwrap();
        assert_eq!(probe.index, 1, "the half-open endpoint goes first");
        let ticket = probe.ticket.expect("a ticket");
        assert!(ticket.is_half_open());
        assert!(ticket.record(PassiveOutcome::Success, later).is_some());
        assert!(picks(&s, 9, later).contains(&1));
    }

    #[test]
    fn available_matches_pick_and_takes_nothing() {
        let s = selector(&[1, 1], 100);
        let now = Instant::now();
        assert!(s.available(now));
        eject(&s, 0, now);
        assert!(s.available(now), "one endpoint left");
        eject(&s, 1, now);
        assert!(!s.available(now));
        assert!(s.pick(now).is_none());
        // Half-open with one unit: available, and asking again takes nothing.
        let later = now + Duration::from_secs(60);
        for _ in 0..3 {
            assert!(s.available(later));
        }
        let chosen = s.pick(later).expect("the half-open unit is still there");
        assert!(chosen.ticket.as_ref().unwrap().is_half_open());
        // Both units of this backend are taken now (each endpoint has one).
        let other = s.pick(later).expect("the other endpoint's unit");
        assert!(!s.available(later), "no unit left");
        drop(other);
        assert!(
            s.available(later),
            "a returned unit makes it available again"
        );
        drop(chosen);
    }

    #[test]
    fn the_cap_returns_the_oldest_ejected_first() {
        let s = selector(&[1, 1, 1, 1], 50);
        let t0 = Instant::now();
        eject(&s, 3, t0);
        eject(&s, 1, t0 + Duration::from_secs(1));
        eject(&s, 2, t0 + Duration::from_secs(2));
        let now = t0 + Duration::from_secs(3);
        assert_eq!(distinct(picks(&s, 12, now)), [0, 3]);
        let status = s.status(now);
        assert_eq!((status.ejected, status.excluded), (3, 2));
    }

    #[test]
    fn ties_in_ejection_time_return_the_lowest_index() {
        let s = selector(&[1, 1, 1, 1], 50);
        let t0 = Instant::now();
        eject(&s, 2, t0);
        eject(&s, 1, t0);
        eject(&s, 3, t0 + Duration::from_secs(1));
        assert_eq!(distinct(picks(&s, 12, t0 + Duration::from_secs(2))), [0, 1]);
    }

    #[test]
    fn an_endpoint_returned_by_the_cap_gets_no_ticket_and_reports_unhealthy() {
        let s = selector(&[1, 1], 50);
        let now = Instant::now();
        eject(&s, 0, now);
        eject(&s, 1, now + Duration::from_secs(1));
        let later = now + Duration::from_secs(2);
        let chosen = s.pick(later).unwrap();
        assert_eq!(
            chosen.index, 0,
            "cap 1: the oldest ejected takes traffic again"
        );
        assert!(chosen.ticket.is_none(), "its outcomes are not recorded");
        assert_eq!(
            s.gauge(later),
            [
                ("10.0.0.0:80".to_string(), 0.0),
                ("10.0.0.1:80".to_string(), 0.0)
            ]
        );
    }

    #[test]
    fn no_endpoint_only_when_the_cap_is_every_endpoint() {
        for (pct, some) in [(100, false), (99, true), (50, true), (0, true)] {
            let s = selector(&[1, 1], pct);
            let now = Instant::now();
            eject(&s, 0, now);
            eject(&s, 1, now);
            assert_eq!(s.pick(now).is_some(), some, "max_ejected_percent {pct}");
        }
    }

    #[test]
    fn a_half_open_endpoint_takes_exactly_its_budget_before_the_others() {
        let s = selector_with(
            &[1, 1],
            health(None, Some(passive(1, 1_000, 10_000, 2)), 100),
        );
        let t0 = Instant::now();
        eject(&s, 1, t0);
        let t1 = t0 + Duration::from_secs(1);
        let first = s.pick(t1).unwrap();
        let second = s.pick(t1).unwrap();
        assert_eq!((first.index, second.index), (1, 1));
        assert!(
            picks(&s, 6, t1).iter().all(|&i| i == 0),
            "budget spent: endpoint 1 is excluded"
        );
        drop((first, second));
    }

    #[test]
    fn a_dropped_ticket_returns_its_half_open_unit() {
        let s = selector_with(&[1], health(None, Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        eject(&s, 0, t0);
        assert!(s.pick(t0).is_none(), "every endpoint excluded and cap = N");
        let t1 = t0 + Duration::from_secs(1);
        let probe = s.pick(t1).expect("half-open");
        assert!(s.pick(t1).is_none(), "the only unit is taken");
        drop(probe);
        assert_eq!(s.pick(t1).map(|c| c.index), Some(0));
    }

    #[test]
    fn active_only_health_gives_no_ticket_and_follows_probes() {
        let s = selector_with(&[1, 1], health(Some(active(1, 1)), None, 100));
        let now = Instant::now();
        assert!(s.pick(now).unwrap().ticket.is_none());
        assert!(
            s.states()[0]
                .record_probe(Err(Cause::Connect), now)
                .is_some()
        );
        assert!(picks(&s, 4, now).iter().all(|&i| i == 1));
        assert!(s.states()[0].record_probe(Ok(()), now).is_some());
        assert_eq!(distinct(picks(&s, 4, now)), [0, 1]);
        assert!(
            s.states()[0]
                .record_probe(Err(Cause::Connect), now)
                .is_some()
        );
        assert!(
            s.states()[1]
                .record_probe(Err(Cause::Connect), now)
                .is_some()
        );
        assert!(s.pick(now).is_none());
    }

    #[test]
    fn equal_addresses_share_one_gauge_row_counting_the_usable_ones() {
        let h = health(None, Some(passive(1, 60_000, 300_000, 1)), 100);
        let states = (0..3)
            .map(|_| {
                Arc::new(EndpointState::new(
                    "api",
                    "10.0.0.9:80",
                    h.clone(),
                    Fixed::mid(),
                ))
            })
            .collect();
        let s = HealthSelector::new(states, vec![1, 1, 1], &h);
        let now = Instant::now();
        eject(&s, 1, now);
        assert_eq!(s.gauge(now), [("10.0.0.9:80".to_string(), 2.0)]);
    }

    #[test]
    fn status_partitions_the_endpoints() {
        let s = selector_with(
            &[1, 1, 1, 1],
            health(Some(active(1, 1)), Some(passive(1, 1_000, 10_000, 1)), 100),
        );
        let t0 = Instant::now();
        eject(&s, 2, t0); // half-open from t0 + 1 s
        eject(&s, 1, t0 + Duration::from_millis(500)); // ejected until t0 + 1.5 s
        assert!(
            s.states()[3]
                .record_probe(Err(Cause::Connect), t0)
                .is_some()
        );
        assert_eq!(
            s.status(t0 + Duration::from_secs(1)),
            BackendHealthStatus {
                endpoints: 4,
                healthy: 1,
                half_open: 1,
                ejected: 2,
                excluded: 2,
            }
        );
    }

    #[test]
    fn a_ticket_issued_before_an_ejection_is_ignored_after_the_recovery() {
        let s = selector_with(&[1], health(None, Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        let early = s.pick(t0).unwrap().ticket.expect("a ticket");
        let trigger = s.pick(t0).unwrap().ticket.expect("a ticket");
        assert!(trigger.record(FAIL, t0).is_some(), "ejected");
        let t1 = t0 + Duration::from_secs(1);
        let probe = s.pick(t1).unwrap().ticket.expect("a ticket");
        assert!(probe.is_half_open());
        assert!(
            probe.record(PassiveOutcome::Success, t1).is_some(),
            "recovered"
        );
        // The slow request of the earlier period fails after the recovery.
        assert!(early.record(FAIL, t1).is_none(), "ignored");
        assert_eq!(s.status(t1).healthy, 1, "not ejected again");
        // A ticket issued after the recovery still counts.
        let fresh = s.pick(t1).unwrap().ticket.expect("a ticket");
        assert!(!fresh.is_half_open());
        assert!(fresh.record(FAIL, t1).is_some());
        assert_eq!(s.status(t1).ejected, 1);
    }

    #[test]
    fn a_ticket_dropped_after_its_half_open_period_was_decided_returns_nothing() {
        let s = selector_with(
            &[1, 1],
            health(None, Some(passive(1, 1_000, 10_000, 2)), 100),
        );
        let t0 = Instant::now();
        eject(&s, 1, t0);
        let t1 = t0 + Duration::from_secs(1);
        let first = s.pick(t1).unwrap();
        let second = s.pick(t1).unwrap();
        assert_eq!((first.index, second.index), (1, 1));
        assert!(
            first
                .ticket
                .unwrap()
                .record(PassiveOutcome::Success, t1)
                .is_some()
        );
        // Recovered; a new ejection (the second, so 2 s) starts a new
        // half-open period with its own budget.
        eject(&s, 1, t1);
        let t2 = t1 + Duration::from_secs(2);
        drop(second); // from the decided period: must not add a unit to this one
        let a = s.pick(t2).unwrap();
        let b = s.pick(t2).unwrap();
        assert_eq!((a.index, b.index), (1, 1));
        assert_eq!(
            picks(&s, 4, t2),
            [0, 0, 0, 0],
            "budget of 2 spent, no extra unit"
        );
        drop((a, b));
    }
}
