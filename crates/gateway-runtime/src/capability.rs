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

pub const METRICS_EXPOSED: &str = "METRICS_EXPOSED";

/// Telemetry and deadline warnings (owned by V7): a metrics endpoint
/// reachable from other hosts (`/metrics` has no authentication), and the
/// total deadline until Task 5 enforces it.
pub fn telemetry_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let exposed = config
        .native
        .spec
        .telemetry
        .metrics_address
        .parse::<std::net::SocketAddr>()
        .is_ok_and(|a| !a.ip().is_loopback());
    let mut warnings = Vec::new();
    if exposed {
        warnings.push(Problem::new(
            METRICS_EXPOSED,
            "/spec/telemetry/metrics_address",
            "the metrics endpoint is reachable from other hosts and has no authentication",
        ));
    }
    let spec = &config.native.spec;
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
