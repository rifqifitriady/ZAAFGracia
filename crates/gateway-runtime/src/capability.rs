//! What this build of `gatewayd serve` can actually enforce.
//!
//! A gateway must never look like it protects a route with a policy it does
//! not run, so `serve` refuses configurations that bind unavailable
//! capabilities, and warns about configured values it does not apply yet.

use gateway_config::{CompiledConfig, ListenerProtocol, Problem};

pub const CAPABILITY_UNAVAILABLE: &str = "CAPABILITY_UNAVAILABLE";
pub const NOT_ENFORCED: &str = "NOT_ENFORCED";

/// Problems that make the configuration unservable by this build.
pub fn unavailable_capabilities(config: &CompiledConfig) -> Vec<Problem> {
    let mut problems = Vec::new();
    let mut add = |pointer: String, message: &str| {
        problems.push(Problem::new(CAPABILITY_UNAVAILABLE, pointer, message));
    };
    for (i, b) in config.backends.iter().enumerate() {
        if b.tls.is_some() {
            add(
                format!("/spec/backends/{i}/tls/enabled"),
                "upstream TLS is not available in this build (planned for V3)",
            );
        }
        // Plaintext upstream HTTP/2 (h2c) is supported: Pingora 0.9.1 speaks
        // h2c to a plaintext peer whose ALPN is H2. Proven by the E2E suite.
    }
    for (i, r) in config.routes.iter().enumerate() {
        if !r.policy_ids.is_empty() {
            add(
                format!("/spec/routes/{i}/policy_ids"),
                "JWT and rate-limit policies are not enforced by this build (planned for V4); remove them to serve",
            );
        }
        if !r.plugin_ids.is_empty() {
            add(
                format!("/spec/routes/{i}/plugin_ids"),
                "Lua plugins are not available in this build (planned for V5); remove them to serve",
            );
        }
    }
    problems
}

/// Configured values that are accepted but not applied yet.
pub fn startup_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let spec = &config.native.spec;
    let mut warnings = vec![
        Problem::new(
            NOT_ENFORCED,
            "/spec/admin/socket_path",
            "the admin socket is not opened by this build (planned for V6)",
        ),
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
    for (i, l) in spec.listeners.iter().enumerate() {
        if l.protocol == ListenerProtocol::Http && l.tls.is_some() {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/listeners/{i}/tls"),
                "tls is ignored because the listener protocol is HTTP",
            ));
        }
    }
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
    for i in 0..spec.policies.len() {
        warnings.push(Problem::new(
            NOT_ENFORCED,
            format!("/spec/policies/{i}"),
            "policy is defined but not bound to any route and is not loaded",
        ));
    }
    for i in 0..spec.plugins.len() {
        warnings.push(Problem::new(
            NOT_ENFORCED,
            format!("/spec/plugins/{i}"),
            "plugin is defined but not bound to any route and is not loaded",
        ));
    }
    warnings
}
