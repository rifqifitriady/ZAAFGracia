//! What this build of `gatewayd serve` can actually enforce.
//!
//! A gateway must never look like it protects a route with a policy it does
//! not run, so `serve` refuses configurations that bind unavailable
//! capabilities, and warns about configured values it does not apply yet.
//! JWT and rate-limit policies and Lua plugins are enforced by this build.
//! Python plugins (C4) compile and check, but nothing calls a plugin server
//! yet, so a route that binds one is refused instead of served unprotected.

use gateway_config::{CompiledConfig, ListenerProtocol, Problem};

pub const CAPABILITY_UNAVAILABLE: &str = "CAPABILITY_UNAVAILABLE";
pub const NOT_ENFORCED: &str = "NOT_ENFORCED";
/// A plugin server may accept more concurrent calls than the whole gateway.
pub const PLUGIN_SERVER_CAPACITY: &str = "PLUGIN_SERVER_CAPACITY";
/// A bound Python plugin can build a request larger than its server accepts.
pub const PLUGIN_PAYLOAD_RISK: &str = "PLUGIN_PAYLOAD_RISK";

/// Problems that make the configuration unservable by this build.
///
/// A Python plugin bound by a route is refused: until the runtime calls
/// plugin servers (C4b) serving the route would skip a plugin the document
/// promises. An entry no route binds is never loaded and only warns. The
/// message names no value of the document.
pub fn unavailable_capabilities(config: &CompiledConfig) -> Vec<Problem> {
    let spec = &config.native.spec;
    spec.plugins
        .iter()
        .enumerate()
        .filter(|(_, plugin)| plugin.as_python().is_some() && is_bound(config, plugin.id()))
        .map(|(i, _)| {
            Problem::new(
                CAPABILITY_UNAVAILABLE,
                format!("/spec/plugins/{i}"),
                "Python plugins are not available in this build; unbind the plugin from its routes",
            )
        })
        .collect()
}

pub(crate) fn is_bound(config: &CompiledConfig, plugin_id: &str) -> bool {
    config
        .routes
        .iter()
        .any(|r| r.plugin_ids.iter().any(|id| id == plugin_id))
}

/// Configured values that are accepted but not applied yet.
pub fn startup_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let mut warnings = admin_warnings(config);
    warnings.extend(telemetry_warnings(config));
    warnings.extend(other_warnings(config));
    warnings
}

/// Admin socket settings this build does not apply. Empty since V6: the
/// admin socket is opened by `serve`. Kept because the seam split exposes it.
pub fn admin_warnings(_config: &CompiledConfig) -> Vec<Problem> {
    Vec::new()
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
        if !is_bound(config, plugin.id()) {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/plugins/{i}"),
                "plugin is defined but not bound to any route and is not loaded",
            ));
        }
    }
    warnings.extend(plugin_server_warnings(config));
    warnings
}

/// Python plugin servers: unused ones, ones that can outgrow the gateway,
/// and bindings whose worst-case request exceeds what the server accepts.
fn plugin_server_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let spec = &config.native.spec;
    let mut warnings = Vec::new();
    for (i, server) in config.plugin_servers.iter().enumerate() {
        if !config.python_plugins.iter().any(|p| p.server == server.id) {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/plugin_servers/{i}"),
                "plugin server is not used",
            ));
        }
        let worst_case = u64::from(server.max_in_flight) + u64::from(server.queue_capacity);
        if worst_case > spec.limits.max_in_flight {
            warnings.push(Problem::new(
                PLUGIN_SERVER_CAPACITY,
                format!("/spec/plugin_servers/{i}/max_in_flight"),
                "max_in_flight plus queue_capacity exceeds limits.max_in_flight; the gateway limit applies first",
            ));
        }
    }
    for (i, plugin) in spec.plugins.iter().enumerate() {
        let Some(compiled) = config.python_plugin(plugin.id()) else {
            continue;
        };
        let Some(server) = config.plugin_server(&compiled.server) else {
            continue;
        };
        if is_bound(config, plugin.id())
            && compiled.worst_case_request_bytes() > server.max_request_bytes as usize
        {
            warnings.push(Problem::new(
                PLUGIN_PAYLOAD_RISK,
                format!("/spec/plugins/{i}"),
                "the worst-case request can exceed the server's max_request_bytes; such a request fails the plugin call",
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
