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

/// Not a loopback address. `::ffff:127.0.0.1` is loopback too.
fn reachable_from_other_hosts(address: std::net::SocketAddr) -> bool {
    !address.ip().to_canonical().is_loopback()
}

/// Telemetry warnings (owned by V7): a metrics endpoint reachable from other
/// hosts. `/metrics` has no authentication.
pub fn telemetry_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let exposed = config
        .native
        .spec
        .telemetry
        .metrics_address
        .parse::<std::net::SocketAddr>()
        .is_ok_and(reachable_from_other_hosts);
    if exposed {
        vec![Problem::new(
            METRICS_EXPOSED,
            "/spec/telemetry/metrics_address",
            "the metrics endpoint is reachable from other hosts and has no authentication",
        )]
    } else {
        Vec::new()
    }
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_non_loopback_metrics_addresses_are_exposed() {
        let exposed = |a: &str| reachable_from_other_hosts(a.parse().unwrap());
        assert!(!exposed("127.0.0.1:9090"));
        assert!(!exposed("[::1]:9090"));
        assert!(!exposed("[::ffff:127.0.0.1]:9090"));
        assert!(exposed("0.0.0.0:9090"));
        assert!(exposed("[::]:9090"));
        assert!(exposed("10.0.0.5:9090"));
    }
}
