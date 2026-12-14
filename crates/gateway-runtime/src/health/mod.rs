//! Upstream health (E3): per-endpoint state shared across generations,
//! selection that leaves excluded endpoints out, the probe scheduler and the
//! Pingora prober. Spec: docs/superpowers/specs/2026-12-14-upstream-health-e3-design.md.

use std::collections::hash_map::DefaultHasher;
use std::collections::{HashMap, HashSet};
use std::hash::{Hash, Hasher};
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Instant;

use gateway_config::{BackendProtocol, CompiledBackend, CompiledConfig, CompiledHealth};
use serde_json::json;

use crate::events::{Level, Telemetry, emit};
use crate::generation::guarded;

/// Gateway error code when no backend of the route has a usable endpoint
/// (503, decided before any upstream I/O, never retried).
pub const NO_HEALTHY_UPSTREAM: &str = "no_healthy_upstream";

mod probe;
mod registry;
mod select;
mod state;

pub use probe::{MAX_PROBE_HEAD_BYTES, PingoraProber};
pub use registry::{HEALTH_THREAD, HealthProbes, MAX_PROBES_IN_FLIGHT, ProbeTarget, Prober};
pub use select::{BackendHealthStatus, Chosen, HealthSelector, HealthTicket};
pub use state::{
    Admission, Admitted, EndpointState, EndpointStatus, EndpointView, Jitter, SplitMix,
};

/// Why an endpoint left or rejoined traffic.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Reason {
    Active,
    Passive,
}

impl Reason {
    pub fn as_str(self) -> &'static str {
        match self {
            Reason::Active => "active",
            Reason::Passive => "passive",
        }
    }
}

/// What made a probe or a request a failure (event field `cause`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Cause {
    Connect,
    Timeout,
    Tls,
    /// A probe head outside `expected_status`.
    Status,
    /// A real response head with status 500 to 599.
    Status5xx,
}

impl Cause {
    pub fn as_str(self) -> &'static str {
        match self {
            Cause::Connect => "connect",
            Cause::Timeout => "timeout",
            Cause::Tls => "tls",
            Cause::Status => "status",
            Cause::Status5xx => "status_5xx",
        }
    }
}

/// One real-traffic outcome for passive detection (spec §5).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PassiveOutcome {
    Success,
    Failure(Cause),
}

/// A change of an endpoint's usability, reported as an event and a metric.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Transition {
    /// Into active `unhealthy` or passive `ejected` (also from half-open).
    /// `ejection_ms` (jittered) and `ejections` (`n`) are set for passive.
    Ejected {
        reason: Reason,
        cause: Cause,
        ejection_ms: Option<u64>,
        ejections: Option<u32>,
    },
    Recovered {
        reason: Reason,
    },
}

/// One generation's health state: a selector per backend with `health`.
/// Endpoint states are shared with other generations by key (spec §6).
pub struct UpstreamHealth {
    /// By backend index; `None` for a backend without `health`.
    backends: Vec<Option<HealthSet>>,
}

struct HealthSet {
    id: String,
    /// Endpoint keys, by endpoint index.
    keys: Vec<u64>,
    selector: HealthSelector,
}

/// An endpoint state a reload replaced (spec §6), reported as `state_reset`
/// with kind `upstream_health`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HealthReset {
    pub backend: String,
    /// The endpoint's `address` as written.
    pub endpoint: String,
}

/// `(backend id, address as written, ordinal among the backend's equal
/// addresses, resolved socket address, protocol, tls block, pool key,
/// health block)`, hashed like `policy_fingerprint`. The weight is not part
/// of it. The pool key hashes the backend id with its CA certificates, so a
/// `ca_file` whose contents changed is a new key too.
fn endpoint_key(
    backend: &CompiledBackend,
    index: usize,
    address: SocketAddr,
    pool_key: u64,
    health: &CompiledHealth,
) -> u64 {
    let written = &backend.endpoints[index].address;
    let ordinal = backend.endpoints[..index]
        .iter()
        .filter(|e| e.address == *written)
        .count();
    let mut hasher = DefaultHasher::new();
    backend.id.hash(&mut hasher);
    written.hash(&mut hasher);
    ordinal.hash(&mut hasher);
    address.hash(&mut hasher);
    (backend.protocol == BackendProtocol::Http2).hash(&mut hasher);
    backend
        .tls
        .as_ref()
        .map(|t| (&t.server_name, &t.ca_file))
        .hash(&mut hasher);
    pool_key.hash(&mut hasher);
    health.hash(&mut hasher);
    hasher.finish()
}

impl UpstreamHealth {
    /// Builds the health state of `config`: an endpoint whose key matches one
    /// in `previous` shares its state (counters, ejection, `n`, probe task);
    /// any other starts healthy. Returns one `HealthReset` per endpoint of a
    /// backend that already had `health` whose key matched nothing; a new
    /// backend, or one gaining or losing `health`, is not a reset.
    /// `addresses` and `pool_keys` are the snapshot's, by backend index.
    pub fn carry_over(
        config: &CompiledConfig,
        addresses: &[Vec<SocketAddr>],
        pool_keys: &[u64],
        previous: Option<&UpstreamHealth>,
    ) -> (Self, Vec<HealthReset>) {
        let mut known: HashMap<u64, &Arc<EndpointState>> = HashMap::new();
        let mut had_health: HashSet<&str> = HashSet::new();
        for set in previous
            .into_iter()
            .flat_map(|p| p.backends.iter().flatten())
        {
            had_health.insert(set.id.as_str());
            for (key, state) in set.keys.iter().zip(set.selector.states()) {
                known.insert(*key, state);
            }
        }
        let mut resets = Vec::new();
        let backends = config
            .backends
            .iter()
            .enumerate()
            .map(|(b, backend)| {
                let health = backend.health.as_ref()?;
                let mut keys = Vec::with_capacity(backend.endpoints.len());
                let mut states = Vec::with_capacity(backend.endpoints.len());
                for (j, endpoint) in backend.endpoints.iter().enumerate() {
                    let key = endpoint_key(backend, j, addresses[b][j], pool_keys[b], health);
                    let state = match known.get(&key) {
                        Some(state) => Arc::clone(state),
                        None => {
                            if had_health.contains(backend.id.as_str()) {
                                resets.push(HealthReset {
                                    backend: backend.id.clone(),
                                    endpoint: endpoint.address.clone(),
                                });
                            }
                            Arc::new(EndpointState::new(
                                &backend.id,
                                &endpoint.address,
                                health.clone(),
                                Box::new(SplitMix::new()),
                            ))
                        }
                    };
                    keys.push(key);
                    states.push(state);
                }
                let weights = backend.endpoints.iter().map(|e| e.weight).collect();
                Some(HealthSet {
                    id: backend.id.clone(),
                    keys,
                    selector: HealthSelector::new(states, weights, health),
                })
            })
            .collect();
        (Self { backends }, resets)
    }

    pub fn backend(&self, index: usize) -> Option<&HealthSelector> {
        self.backends.get(index)?.as_ref().map(|set| &set.selector)
    }

    /// `(backend id, counts)` per backend with `health`, configuration order.
    pub fn status(&self, now: Instant) -> Vec<(String, BackendHealthStatus)> {
        self.backends
            .iter()
            .flatten()
            .map(|set| (set.id.clone(), set.selector.status(now)))
            .collect()
    }

    /// Rows of `gatewayd_upstream_endpoint_healthy`: `((backend id, endpoint
    /// address), 1.0 or 0.0)`, by backend id, then configuration order.
    pub fn gauge(&self, now: Instant) -> Vec<((String, String), f64)> {
        let mut sets: Vec<&HealthSet> = self.backends.iter().flatten().collect();
        sets.sort_by(|a, b| a.id.cmp(&b.id));
        sets.into_iter()
            .flat_map(|set| {
                set.selector
                    .gauge(now)
                    .into_iter()
                    .map(move |(endpoint, value)| ((set.id.clone(), endpoint), value))
            })
            .collect()
    }
}

impl std::fmt::Debug for UpstreamHealth {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let ids: Vec<&str> = self
            .backends
            .iter()
            .flatten()
            .map(|s| s.id.as_str())
            .collect();
        f.debug_struct("UpstreamHealth")
            .field("backends", &ids)
            .finish()
    }
}

/// Writes the event of a transition and counts an ejection (spec §7):
/// `endpoint_ejected` at `warn` (`ejection_ms` and `ejections` for passive),
/// `endpoint_recovered` at `info`. Never the configuration's other values.
pub fn report(telemetry: &dyn Telemetry, state: &EndpointState, transition: &Transition) {
    let (level, event, fields) = transition_event(state, transition);
    emit(level, event, fields);
    if let Transition::Ejected { reason, .. } = transition {
        guarded("upstream_ejection", || {
            telemetry.upstream_ejection(state.backend(), reason.as_str())
        });
    }
}

/// The event line of a transition: level, name and fields.
fn transition_event(
    state: &EndpointState,
    transition: &Transition,
) -> (Level, &'static str, serde_json::Value) {
    match transition {
        Transition::Ejected {
            reason,
            cause,
            ejection_ms,
            ejections,
        } => {
            let mut fields = json!({
                "backend": state.backend(),
                "endpoint": state.endpoint(),
                "reason": reason.as_str(),
                "cause": cause.as_str(),
            });
            if let (Some(ms), Some(n)) = (ejection_ms, ejections) {
                fields["ejection_ms"] = json!(ms);
                fields["ejections"] = json!(n);
            }
            (Level::Warn, "endpoint_ejected", fields)
        }
        Transition::Recovered { reason } => (
            Level::Info,
            "endpoint_recovered",
            json!({
                "backend": state.backend(),
                "endpoint": state.endpoint(),
                "reason": reason.as_str(),
            }),
        ),
    }
}

#[cfg(test)]
pub(crate) mod testing {
    //! Builders shared by the health unit tests.

    use gateway_config::{CompiledActiveHealth, CompiledHealth, CompiledPassiveHealth};

    use super::Jitter;

    /// Replays `values` in a loop. `Fixed::mid()` makes every jitter factor
    /// exactly 1.0 (`0.9 + 0.2 × 0.5`).
    pub struct Fixed {
        values: Vec<f64>,
        next: usize,
    }

    impl Fixed {
        pub fn new(values: &[f64]) -> Box<Self> {
            Box::new(Self {
                values: values.to_vec(),
                next: 0,
            })
        }

        pub fn mid() -> Box<Self> {
            Self::new(&[0.5])
        }
    }

    impl Jitter for Fixed {
        fn unit(&mut self) -> f64 {
            let value = self.values[self.next % self.values.len()];
            self.next += 1;
            value
        }
    }

    pub fn active(unhealthy: u32, healthy: u32) -> CompiledActiveHealth {
        CompiledActiveHealth {
            interval_ms: 1_000,
            timeout_ms: 500,
            healthy_threshold: healthy,
            unhealthy_threshold: unhealthy,
            path: Some("/healthz".into()),
            status_min: 200,
            status_max: 399,
            host: None,
        }
    }

    pub fn passive(
        failures: u32,
        ejection_ms: u64,
        max_ejection_ms: u64,
        half_open: u32,
    ) -> CompiledPassiveHealth {
        CompiledPassiveHealth {
            consecutive_failures: failures,
            ejection_ms,
            max_ejection_ms,
            half_open_requests: half_open,
        }
    }

    pub fn health(
        active: Option<CompiledActiveHealth>,
        passive: Option<CompiledPassiveHealth>,
        max_ejected_percent: u8,
    ) -> CompiledHealth {
        CompiledHealth {
            active,
            passive,
            max_ejected_percent,
        }
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Mutex;

    use super::testing::{Fixed, health, passive};
    use super::*;

    /// Records every `upstream_ejection` call.
    #[derive(Default)]
    struct Ejections(Mutex<Vec<(String, &'static str)>>);

    impl Telemetry for Ejections {
        fn upstream_ejection(&self, backend: &str, reason: &'static str) {
            self.0.lock().unwrap().push((backend.to_string(), reason));
        }
    }

    #[test]
    fn transition_events_carry_exactly_their_fields() {
        let state = EndpointState::new(
            "api",
            "10.0.0.1:80",
            health(None, Some(passive(1, 1_000, 8_000, 1)), 100),
            Fixed::mid(),
        );
        let passive = Transition::Ejected {
            reason: Reason::Passive,
            cause: Cause::Status5xx,
            ejection_ms: Some(1_042),
            ejections: Some(2),
        };
        assert_eq!(
            transition_event(&state, &passive),
            (
                Level::Warn,
                "endpoint_ejected",
                json!({"backend": "api", "endpoint": "10.0.0.1:80", "reason": "passive",
                       "cause": "status_5xx", "ejection_ms": 1_042, "ejections": 2})
            )
        );
        let active = Transition::Ejected {
            reason: Reason::Active,
            cause: Cause::Tls,
            ejection_ms: None,
            ejections: None,
        };
        assert_eq!(
            transition_event(&state, &active),
            (
                Level::Warn,
                "endpoint_ejected",
                json!({"backend": "api", "endpoint": "10.0.0.1:80", "reason": "active",
                       "cause": "tls"})
            )
        );
        let recovered = Transition::Recovered {
            reason: Reason::Active,
        };
        assert_eq!(
            transition_event(&state, &recovered),
            (
                Level::Info,
                "endpoint_recovered",
                json!({"backend": "api", "endpoint": "10.0.0.1:80", "reason": "active"})
            )
        );
    }

    #[test]
    fn report_counts_an_ejection_and_never_a_recovery() {
        let state = EndpointState::new(
            "api",
            "10.0.0.1:80",
            health(None, Some(passive(1, 1_000, 8_000, 1)), 100),
            Fixed::mid(),
        );
        let telemetry = Ejections::default();
        let ejected = Transition::Ejected {
            reason: Reason::Passive,
            cause: Cause::Status5xx,
            ejection_ms: Some(1_000),
            ejections: Some(1),
        };
        report(&telemetry, &state, &ejected);
        report(
            &telemetry,
            &state,
            &Transition::Recovered {
                reason: Reason::Passive,
            },
        );
        let active = Transition::Ejected {
            reason: Reason::Active,
            cause: Cause::Timeout,
            ejection_ms: None,
            ejections: None,
        };
        report(&telemetry, &state, &active);
        assert_eq!(
            *telemetry.0.lock().unwrap(),
            [
                ("api".to_string(), "passive"),
                ("api".to_string(), "active")
            ]
        );
    }
}
