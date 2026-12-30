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
        // The introspection series of a policy that is no longer configured go now:
        // they carry no route, so the drain of old generations does not own them.
        let policies: HashSet<&str> = config.native.spec.policies.iter().map(|p| p.id()).collect();
        self.metrics.retain_policies(&|id| policies.contains(id));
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

    fn introspection(
        &self,
        policy: &str,
        outcome: &'static str,
        call: Option<Duration>,
        cache_entries: u64,
    ) {
        self.metrics
            .introspection(policy, outcome, call, cache_entries);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{CompileContext, compile_config, parse_config};
    use serde_json::{Value, json};

    fn config_with_policies(ids: &[&str]) -> CompiledConfig {
        let mut doc: Value = serde_json::from_str(include_str!(
            "../../../examples/standalone/gateway-versioning.json"
        ))
        .unwrap();
        let policies: Vec<Value> = ids
            .iter()
            .map(|id| {
                json!({
                    "id": id, "kind": "introspection",
                    "endpoint": "https://idp.example.test/introspect",
                    "issuer": "https://idp.example.test", "audience": "orders",
                    "client_auth": {"type": "bearer", "token_ref": "introspection-token"}
                })
            })
            .collect();
        doc["spec"]["policies"] = Value::Array(policies);
        for route in doc["spec"]["routes"].as_array_mut().unwrap() {
            route["policy_ids"] = json!([]);
        }
        compile_config(
            parse_config(doc.to_string().as_bytes()).unwrap(),
            &CompileContext::standalone(),
        )
        .unwrap()
    }

    #[test]
    fn an_introspection_request_reaches_the_metrics_with_its_policy_and_outcome() {
        let metrics = Arc::new(Metrics::new("t"));
        let telemetry = GatewayTelemetry::new(Arc::clone(&metrics));
        telemetry.introspection("idp", "active", Some(Duration::from_millis(20)), 3);
        telemetry.introspection("idp", "hit", None, 3);
        let text = metrics.render();
        assert!(
            text.contains(
                "gatewayd_introspection_requests_total{policy=\"idp\",outcome=\"active\"} 1"
            ),
            "{text}"
        );
        assert!(
            text.contains(
                "gatewayd_introspection_requests_total{policy=\"idp\",outcome=\"hit\"} 1"
            ),
            "{text}"
        );
        assert!(
            text.contains("gatewayd_introspection_cache_entries{policy=\"idp\"} 3"),
            "{text}"
        );
    }

    #[test]
    fn publishing_a_configuration_drops_the_series_of_a_policy_it_no_longer_has() {
        let metrics = Arc::new(Metrics::new("t"));
        let telemetry = GatewayTelemetry::new(Arc::clone(&metrics));
        metrics.introspection("kept", "hit", None, 1);
        metrics.introspection("gone", "hit", None, 1);
        telemetry.config_published(&config_with_policies(&["kept"]));
        let text = metrics.render();
        assert!(text.contains("policy=\"kept\""), "{text}");
        assert!(!text.contains("policy=\"gone\""), "{text}");
    }
}
