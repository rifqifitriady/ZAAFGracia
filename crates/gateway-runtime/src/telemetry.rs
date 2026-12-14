//! The `Telemetry` used by `gatewayd serve`: it feeds the metrics registry.

use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use gateway_telemetry::{Metrics, Observation, StreamGuard};

use crate::events::Telemetry;

/// Feeds the metrics registry. The reload work (V6) writes the `state_reset`
/// and `generation_drained` event lines itself, so those hooks stay no-ops.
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

    fn retained_generations(&self, count: u64) {
        self.metrics.set_retained_generations(count);
    }

    fn observe(&self, obs: &Observation<'_>) {
        self.metrics.observe(obs);
    }

    fn stream_started(&self) -> Option<StreamGuard> {
        Some(self.metrics.stream_started())
    }
}
