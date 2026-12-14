//! Upstream health (E3): per-endpoint state shared across generations,
//! selection that leaves excluded endpoints out, the probe scheduler and the
//! Pingora prober. Spec: docs/superpowers/specs/2026-12-14-upstream-health-e3-design.md.

mod select;
mod state;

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
