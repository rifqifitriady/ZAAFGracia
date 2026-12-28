//! What this build of `gatewayd serve` can actually enforce.
//!
//! A gateway must never look like it protects a route with a policy it does
//! not run, so `serve` refuses configurations that bind unavailable
//! capabilities, and warns about configured values it does not apply yet.
//! JWT and rate-limit policies, Lua plugins and Python plugins are enforced
//! by this build. The response cache is enforced for public responses only:
//! a `partition` other than `none` needs the identity work of E2 and is
//! refused until then.

use gateway_config::{CachePartition, CompiledConfig, ListenerProtocol, Method, Problem};

pub const CAPABILITY_UNAVAILABLE: &str = "CAPABILITY_UNAVAILABLE";
pub const NOT_ENFORCED: &str = "NOT_ENFORCED";
/// A plugin server may accept more concurrent calls than the whole gateway.
pub const PLUGIN_SERVER_CAPACITY: &str = "PLUGIN_SERVER_CAPACITY";
/// A bound Python plugin can build a request larger than its server accepts.
pub const PLUGIN_PAYLOAD_RISK: &str = "PLUGIN_PAYLOAD_RISK";

/// Settings the document asks for that this build cannot enforce, so that
/// serving would silently skip them. Python plugins are called by the runtime
/// (`python_set.rs`), and a plugin server that cannot be reached or does not
/// match fails the prepare with `PLUGIN_UNAVAILABLE` or `PLUGIN_INVALID`
/// instead. What remains is a response cache partitioned by identity, which
/// waits for E2. The seam is shared by `serve`, reload and the managed first
/// snapshot, like `admin_warnings`.
pub fn unavailable_capabilities(config: &CompiledConfig) -> Vec<Problem> {
    let mut problems = Vec::new();
    for (i, policy) in config.native.spec.policies.iter().enumerate() {
        let gateway_config::Policy::ResponseCache(cache) = policy else {
            continue;
        };
        if cache.partition.is_some_and(|p| p != CachePartition::None) {
            problems.push(Problem::new(
                CAPABILITY_UNAVAILABLE,
                format!("/spec/policies/{i}/partition"),
                "this build cannot partition the cache by identity",
            ));
        }
    }
    problems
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
    warnings.extend(response_cache_warnings(config));
    warnings
}

/// The response cache: a store nothing uses, a policy no request can reach, and
/// credentials that make every request bypass it.
fn response_cache_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let spec = &config.native.spec;
    let mut warnings = Vec::new();
    if spec.response_cache_store.is_some() && !config.routes.iter().any(|r| r.cache.is_some()) {
        warnings.push(Problem::new(
            NOT_ENFORCED,
            "/spec/response_cache_store",
            "the store stays empty because no route binds response_cache",
        ));
    }
    for (index, route) in config.routes.iter().enumerate() {
        let Some(cache) = &route.cache else { continue };
        let reads = route.matches.iter().any(|m| {
            m.methods.is_empty()
                || m.methods
                    .iter()
                    .any(|method| matches!(method, Method::GET | Method::HEAD))
        });
        if !reads {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/routes/{index}"),
                "response_cache never applies: the route does not match GET or HEAD",
            ));
        }
        let authenticated = spec.policies.iter().any(|p| {
            matches!(p, gateway_config::Policy::Jwt(_))
                && route.policy_ids.iter().any(|id| id == p.id())
        });
        if authenticated
            && cache.partition == CachePartition::None
            && let Some(position) = spec.policies.iter().position(|p| p.id() == cache.policy_id)
        {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/policies/{position}/partition"),
                "requests that carry credentials bypass the cache while partition is none",
            ));
        }
    }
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
