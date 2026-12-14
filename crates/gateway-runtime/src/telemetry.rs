//! The `Telemetry` used by `gatewayd serve`: it feeds the metrics registry.

use std::collections::HashSet;
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use gateway_config::CompiledConfig;
use gateway_telemetry::{Metrics, Observation, StreamGuard};

use crate::events::{Telemetry, set_level};

/// Feeds the metrics registry and applies a reloaded `log_level`. The reload
/// work (V6) writes the `state_reset` and `generation_drained` event lines
/// itself, so those hooks stay no-ops: one line per event.
pub struct GatewayTelemetry {
    metrics: Arc<Metrics>,
}

impl GatewayTelemetry {
    pub fn new(metrics: Arc<Metrics>) -> Self {
        Self { metrics }
    }

    pub fn metrics(&self) -> &Arc<Metrics> {
        &self.metrics
    }
}

impl Telemetry for GatewayTelemetry {
    fn reload_result(&self, result: &'static str) {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0.0, |d| d.as_secs_f64());
        self.metrics.reload_result(result, now);
    }

    /// Only what takes effect at publish. Series of removed routes and
    /// backends are pruned in `generations_dropped`, once the generations
    /// that served them are gone; the registry learns the published backend
    /// ids so it keeps recording their upstream-health samples.
    fn config_published(&self, config: &CompiledConfig) {
        set_level(config.native.spec.telemetry.log_level.into());
        self.metrics
            .backends_published(config.backends.iter().map(|b| b.id.clone()));
    }

    fn retained_generations(&self, count: u64) {
        self.metrics.set_retained_generations(count);
    }

    fn generations_dropped(&self, routes: &HashSet<String>, backends: &HashSet<String>) {
        self.metrics.retain_routes(&|route| routes.contains(route));
        self.metrics
            .retain_backends(&|backend| backends.contains(backend));
    }

    fn observe(&self, obs: &Observation<'_>) {
        self.metrics.observe(obs);
    }

    fn stream_started(&self) -> Option<StreamGuard> {
        Some(self.metrics.stream_started())
    }

    fn upstream_ejection(&self, backend: &str, reason: &'static str) {
        self.metrics.upstream_ejection(backend, reason);
    }

    fn upstream_probe(&self, backend: &str, result: &'static str, duration: Option<Duration>) {
        self.metrics.upstream_probe(backend, result, duration);
    }
}
