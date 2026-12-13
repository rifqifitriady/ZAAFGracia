//! What this build of `gatewayd serve` can actually enforce.
//!
//! A gateway must never look like it protects a route with a policy it does
//! not run, so `serve` refuses configurations that bind unavailable
//! capabilities, and warns about configured values it does not apply yet.
//! Every capability a route can bind (JWT and rate-limit policies, Lua
//! plugins) is enforced by this build, so nothing is refused today.

use gateway_config::{CompiledConfig, ListenerProtocol, Problem};

pub const CAPABILITY_UNAVAILABLE: &str = "CAPABILITY_UNAVAILABLE";
pub const NOT_ENFORCED: &str = "NOT_ENFORCED";

/// Problems that make the configuration unservable by this build.
///
/// Empty since V5: JWT and rate-limit policies (V4) and Lua plugins (V5)
/// are all enforced. Kept so `serve` and `check` stay ready for the next
/// capability that compiles before it can be enforced.
pub fn unavailable_capabilities(_config: &CompiledConfig) -> Vec<Problem> {
    Vec::new()
}

/// Configured values that are accepted but not applied yet.
pub fn startup_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let mut warnings = admin_warnings(config);
    warnings.extend(telemetry_warnings(config));
    warnings.extend(other_warnings(config));
    warnings
}

/// Admin socket settings this build does not apply (owned by V6).
pub fn admin_warnings(_config: &CompiledConfig) -> Vec<Problem> {
    vec![Problem::new(
        NOT_ENFORCED,
        "/spec/admin/socket_path",
        "the admin socket is not opened by this build (planned for V6)",
    )]
}

/// Telemetry and deadline settings this build does not apply (owned by V7).
pub fn telemetry_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let spec = &config.native.spec;
    let mut warnings = vec![
        Problem::new(
            NOT_ENFORCED,
            "/spec/telemetry/metrics_address",
            "the metrics endpoint is not opened by this build (planned for V7)",
        ),
        Problem::new(
            NOT_ENFORCED,
            "/spec/telemetry/log_level",
            "log_level is not applied yet (planned for V7); one access log line is written per request",
        ),
    ];
    if spec.timeouts.total_ms > 0 {
        warnings.push(Problem::new(NOT_ENFORCED, "/spec/timeouts/total_ms", "the total request deadline is not enforced yet; connect, upstream header and idle timeouts are"));
    }
    for (i, r) in spec.routes.iter().enumerate() {
        if r.total_timeout_ms.is_some_and(|t| t > 0) {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/routes/{i}/total_timeout_ms"),
                "the total request deadline is not enforced yet",
            ));
        }
    }
    warnings
}

/// Everything else: TLS on plain listeners, unbound policies and plugins.
fn other_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let spec = &config.native.spec;
    let mut warnings = Vec::new();
    for (i, l) in spec.listeners.iter().enumerate() {
        if l.protocol == ListenerProtocol::Http && l.tls.is_some() {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/listeners/{i}/tls"),
                "tls is ignored because the listener protocol is HTTP",
            ));
        }
    }
    for (i, policy) in spec.policies.iter().enumerate() {
        if !spec
            .routes
            .iter()
            .any(|r| r.policy_ids.iter().any(|id| id == policy.id()))
        {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/policies/{i}"),
                "policy is not bound to any route and is not loaded",
            ));
        }
    }
    for (i, plugin) in spec.plugins.iter().enumerate() {
        if !config
            .routes
            .iter()
            .any(|r| r.plugin_ids.contains(&plugin.id))
        {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/plugins/{i}"),
                "plugin is defined but not bound to any route and is not loaded",
            ));
        }
    }
    warnings
}
