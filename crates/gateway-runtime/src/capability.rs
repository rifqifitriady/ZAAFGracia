//! What this build of `gatewayd serve` can actually enforce.
//!
//! A gateway must never look like it protects a route with a policy it does
//! not run, so `serve` refuses configurations that bind unavailable
//! capabilities, and warns about configured values it does not apply yet.
//! JWT and rate-limit policies, JWT identity and authorization policies, Lua
//! plugins and Python plugins are enforced by this build. Credential sets,
//! API key policies and client_cert policies with a `credential_set` are
//! enforced by a managed node only: a standalone process refuses them. The
//! response cache
//! is enforced for public responses only: a `partition` other than `none`
//! needs the identity work of E2 and is refused until then.

use gateway_config::{CachePartition, CompiledConfig, ListenerProtocol, Method, Policy, Problem};

pub const CAPABILITY_UNAVAILABLE: &str = "CAPABILITY_UNAVAILABLE";
pub const NOT_ENFORCED: &str = "NOT_ENFORCED";
/// A route authenticates callers with a JWT policy and binds no authorization policy (E2b1).
pub const AUTHORIZATION_NOT_BOUND: &str = "AUTHORIZATION_NOT_BOUND";

/// A key set keeps accepting its last set after it went stale: a key revoked
/// during a partition is honoured for up to `max_stale_seconds +
/// stale_grace_seconds`.
pub const CREDENTIAL_STALE_ACCEPT: &str = "CREDENTIAL_STALE_ACCEPT";

/// A managed node declares key sets and has no cache: after a restart it
/// forgets which credentials were revoked, and every route that binds a key
/// answers 503 until the control plane is reachable again.
pub const CREDENTIALS_NOT_PERSISTED: &str = "CREDENTIALS_NOT_PERSISTED";
/// A plugin server may accept more concurrent calls than the whole gateway.
pub const PLUGIN_SERVER_CAPACITY: &str = "PLUGIN_SERVER_CAPACITY";
/// A bound Python plugin can build a request larger than its server accepts.
pub const PLUGIN_PAYLOAD_RISK: &str = "PLUGIN_PAYLOAD_RISK";

/// Which kind of process asks whether a configuration can be enforced.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    /// `gatewayd serve --config`: no control plane, so no secret bundle.
    Standalone,
    /// `gatewayd serve --managed`.
    Managed,
}

/// `unavailable_capabilities_in` for a standalone process.
pub fn unavailable_capabilities(config: &CompiledConfig) -> Vec<Problem> {
    unavailable_capabilities_in(config, Mode::Standalone)
}

/// Settings the document asks for that this process cannot enforce, so that
/// serving would silently skip them. Python plugins have been called by the
/// runtime since C4b (`python_set.rs`), and a plugin server that cannot be
/// reached or does not match fails the prepare with `PLUGIN_UNAVAILABLE` or
/// `PLUGIN_INVALID` instead. What remains is a listener that names its
/// certificate by secret reference, which needs a managed node because a
/// standalone process has no bundle to resolve it from, and a response cache
/// partitioned by identity, which waits for E2. The seam is shared by
/// `serve`, reload and the managed first snapshot, like `admin_warnings`.
pub fn unavailable_capabilities_in(config: &CompiledConfig, mode: Mode) -> Vec<Problem> {
    let mut problems = Vec::new();
    for (i, policy) in config.native.spec.policies.iter().enumerate() {
        let Policy::ResponseCache(cache) = policy else {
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
    if mode == Mode::Standalone {
        // Credential sets arrive from a control plane. A standalone process
        // has none, so a route that binds an API key policy would answer 503
        // for ever; worse would be to serve it unprotected, so the document
        // is refused.
        let spec = &config.native.spec;
        if !spec.credential_sets.is_empty() {
            problems.push(Problem::new(
                CAPABILITY_UNAVAILABLE,
                "/spec/credential_sets",
                "credential sets need a managed node: the control plane sends them",
            ));
        }
        for (i, policy) in spec.policies.iter().enumerate() {
            match policy {
                Policy::ApiKey(_) => problems.push(Problem::new(
                    CAPABILITY_UNAVAILABLE,
                    format!("/spec/policies/{i}"),
                    "an api_key policy needs a managed node: the control plane sends the keys",
                )),
                Policy::ClientCert(cert) if cert.credential_set.is_some() => {
                    problems.push(Problem::new(
                        CAPABILITY_UNAVAILABLE,
                        format!("/spec/policies/{i}/credential_set"),
                        "a client_cert policy with credential_set needs a managed node: the control plane sends the certificates",
                    ))
                }
                _ => {}
            }
        }
        for (i, listener) in config.listeners.iter().enumerate() {
            let by_reference = listener.tls.as_ref().is_some_and(|tls| {
                matches!(tls.source(), Some(gateway_config::TlsSource::Refs { .. }))
            });
            if by_reference {
                problems.push(Problem::new(
                    CAPABILITY_UNAVAILABLE,
                    format!("/spec/listeners/{i}/tls/certificate_ref"),
                    "secret references need a managed node; use certificate_file and private_key_file",
                ));
            }
            if listener
                .client_auth
                .as_ref()
                .is_some_and(|a| matches!(a.ca, gateway_config::CaSourceOwned::Ref(_)))
            {
                problems.push(Problem::new(
                    CAPABILITY_UNAVAILABLE,
                    format!("/spec/listeners/{i}/client_auth/ca_ref"),
                    "secret references need a managed node; use ca_file",
                ));
            }
        }
    }
    problems
}

/// Warning code: a managed node's listener reads its private key from a file.
pub const TLS_KEY_FILE_IN_MANAGED_MODE: &str = "TLS_KEY_FILE_IN_MANAGED_MODE";

/// Notes for a managed node. A listener that reads its private key from a
/// file keeps working, but the key then lives on the node's disk and the
/// control plane cannot rotate it (E2 spec 9.1).
pub fn managed_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let mut warnings = Vec::new();
    for (i, listener) in config.listeners.iter().enumerate() {
        let by_file = listener.tls.as_ref().is_some_and(|tls| {
            matches!(tls.source(), Some(gateway_config::TlsSource::Files { .. }))
        });
        if by_file {
            warnings.push(Problem::new(
                TLS_KEY_FILE_IN_MANAGED_MODE,
                format!("/spec/listeners/{i}/tls/private_key_file"),
                "the private key is read from a file on the node; a private_key_ref keeps it out of the node's disk and lets the control plane rotate it",
            ));
        }
    }
    warnings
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
    warnings.extend(authorization_warnings(config));
    warnings.extend(credential_warnings(config));
    warnings
}

/// `accept_last_known` is a deliberate weakening: say so where the document
/// is checked. `gatewayd check` prints these too.
pub fn credential_warnings(config: &CompiledConfig) -> Vec<Problem> {
    config
        .native
        .spec
        .credential_sets
        .iter()
        .enumerate()
        .filter(|(_, set)| set.accepts_last_known())
        .map(|(i, set)| {
            Problem::new(
                CREDENTIAL_STALE_ACCEPT,
                format!("/spec/credential_sets/{i}/when_stale"),
                format!(
                    "key set `{}` keeps accepting its last set for up to {} seconds past max_stale_seconds: a key revoked during a partition is honoured until then",
                    set.id,
                    set.stale_grace_seconds()
                ),
            )
        })
        .collect()
}

/// Key sets need the node cache to survive a restart: the fence and the
/// revocations are written there, and the configuration of the last good
/// generation is read from there while the control plane is away. Without it
/// the node starts empty each time.
pub fn credential_cache_warnings(config: &CompiledConfig, cache_enabled: bool) -> Vec<Problem> {
    if cache_enabled || config.native.spec.credential_sets.is_empty() {
        return Vec::new();
    }
    vec![Problem::new(
        CREDENTIALS_NOT_PERSISTED,
        "/spec/credential_sets",
        "the node cache is off: a restart forgets which credentials were revoked, and routes that bind an API key answer 503 until the control plane is reachable again",
    )]
}

/// A route whose JWT policy authenticates every caller, and that binds no
/// `authorization` policy, lets every valid token through. That is a
/// legitimate setup (authentication only), so it only warns, and the JWT
/// policy can say it is intended with `allow_any_authenticated`. `gatewayd
/// check` prints these too.
pub fn authorization_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let spec = &config.native.spec;
    let policy = |id: &str| spec.policies.iter().find(|p| p.id() == id);
    let mut warnings = Vec::new();
    for (i, route) in spec.routes.iter().enumerate() {
        let bound: Vec<&Policy> = route
            .policy_ids
            .iter()
            .filter_map(|id| policy(id))
            .collect();
        let open_jwt = bound.iter().find_map(|p| match p {
            Policy::Jwt(jwt) if jwt.allow_any_authenticated != Some(true) => Some(jwt),
            _ => None,
        });
        let has_authorization = bound.iter().any(|p| matches!(p, Policy::Authorization(_)));
        if let Some(jwt) = open_jwt
            && !has_authorization
        {
            warnings.push(Problem::new(
                AUTHORIZATION_NOT_BOUND,
                format!("/spec/routes/{i}/policy_ids"),
                format!(
                    "the route lets every valid token of the JWT policy `{}` through: bind an authorization policy, or set allow_any_authenticated on the JWT policy to say this is intended",
                    jwt.id
                ),
            ));
        }
    }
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

/// Warning code: the route table is empty, so every request is answered 404.
pub const NO_ROUTES: &str = "NO_ROUTES";

/// The warning for an empty route table; `gatewayd check` prints the same one.
pub fn no_routes_warning() -> Problem {
    Problem::new(
        NO_ROUTES,
        "/spec/routes",
        "no route is configured, so every request is answered 404 until routes are attached",
    )
}

/// Everything else: an empty route table, TLS on plain listeners, unbound
/// policies and plugins.
fn other_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let spec = &config.native.spec;
    let mut warnings = Vec::new();
    if spec.routes.is_empty() {
        warnings.push(no_routes_warning());
    }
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
            matches!(p, Policy::Jwt(_) | Policy::ApiKey(_))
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
        // A request identified by a client certificate never reaches the
        // cache, whatever the partition says: the certificate is not a header
        // the key could carry, and the cache never keys on identity for it.
        if spec.policies.iter().any(|p| {
            matches!(p, Policy::ClientCert(_)) && route.policy_ids.iter().any(|id| id == p.id())
        }) {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/routes/{index}/policy_ids"),
                "responses to requests identified by a client certificate are never cached",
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

    fn with_client_ca(ca: serde_json::Value) -> CompiledConfig {
        use gateway_config::{CompileContext, compile_config, parse_config};
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["listeners"][0]["protocol"] = serde_json::json!("HTTPS");
        doc["spec"]["listeners"][0]["tls"] = serde_json::json!({
            "certificate_file": "/etc/gateway/a.pem", "private_key_file": "/etc/gateway/a.key"
        });
        doc["spec"]["listeners"][0]["client_auth"] = ca;
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    #[test]
    fn a_ca_reference_needs_a_managed_node_and_a_ca_file_does_not() {
        let by_reference = with_client_ca(serde_json::json!({"ca_ref": "client-ca"}));
        let problems = unavailable_capabilities_in(&by_reference, Mode::Standalone);
        assert_eq!(problems.len(), 1);
        assert_eq!(problems[0].code, CAPABILITY_UNAVAILABLE);
        assert_eq!(problems[0].pointer, "/spec/listeners/0/client_auth/ca_ref");
        assert!(unavailable_capabilities_in(&by_reference, Mode::Managed).is_empty());
        let by_file = with_client_ca(serde_json::json!({"ca_file": "/etc/gateway/ca.pem"}));
        assert!(unavailable_capabilities_in(&by_file, Mode::Standalone).is_empty());
    }

    /// The cached example route, served over HTTPS with client certificates;
    /// `policy_ids` are bound on the route in this order after the cache.
    fn cached_route_with(extra: serde_json::Value, partition: &str) -> CompiledConfig {
        use gateway_config::{CompileContext, compile_config, parse_config};
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-cache.json"
        );
        let mut doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        let listener = &mut doc["spec"]["listeners"][0];
        listener["protocol"] = serde_json::json!("HTTPS");
        listener["tls"] = serde_json::json!({
            "certificate_file": "/etc/gateway/a.pem", "private_key_file": "/etc/gateway/a.key"
        });
        listener["client_auth"] = serde_json::json!({"ca_file": "/etc/gateway/ca.pem"});
        doc["spec"]["policies"][0]["partition"] = serde_json::json!(partition);
        if !extra.is_null() {
            doc["spec"]["policies"]
                .as_array_mut()
                .unwrap()
                .push(extra.clone());
            doc["spec"]["routes"][0]["policy_ids"]
                .as_array_mut()
                .unwrap()
                .push(extra["id"].clone());
        }
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    #[test]
    fn a_cached_route_that_binds_client_cert_warns_that_certificates_are_never_cached() {
        let certs = serde_json::json!({
            "id": "certs", "kind": "client_cert", "allow_any_authenticated": true,
            "mappings": [{"san_uri": "spiffe://acme/orders", "consumer": "orders"}]
        });
        let said = |warnings: &[Problem]| {
            warnings
                .iter()
                .filter(|w| w.message.contains("client certificate"))
                .map(|w| (w.code, w.pointer.clone()))
                .collect::<Vec<_>>()
        };
        // Whatever the partition: a certificate never gets a cache entry.
        for partition in ["none", "principal"] {
            let config = cached_route_with(certs.clone(), partition);
            let warned = startup_warnings(&config);
            assert_eq!(
                said(&warned),
                [(NOT_ENFORCED, "/spec/routes/0/policy_ids".to_string())],
                "{partition}"
            );
            // The JWT wording about partition none is not used for it.
            assert!(
                !warned.iter().any(|w| w
                    .message
                    .contains("bypass the cache while partition is none")),
                "{partition}"
            );
        }
        // A cached route without a client certificate policy has no such warning.
        let plain = cached_route_with(serde_json::Value::Null, "none");
        assert!(said(&startup_warnings(&plain)).is_empty());
    }

    #[test]
    fn a_standalone_document_with_a_credential_set_is_refused() {
        use gateway_config::{CompileContext, compile_config, parse_config};
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        let listener = &mut doc["spec"]["listeners"][0];
        listener["protocol"] = serde_json::json!("HTTPS");
        listener["tls"] = serde_json::json!({
            "certificate_file": "/etc/gateway/a.pem", "private_key_file": "/etc/gateway/a.key"
        });
        listener["client_auth"] = serde_json::json!({"ca_file": "/etc/gateway/ca.pem"});
        doc["spec"]["credential_sets"] =
            serde_json::json!([{"id": "certs", "kind": "client_cert"}]);
        doc["spec"]["policies"] = serde_json::json!([
            {"id": "mtls", "kind": "client_cert", "credential_set": "certs",
             "allow_any_authenticated": true}
        ]);
        doc["spec"]["routes"][0]["policy_ids"] = serde_json::json!(["mtls"]);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        let found: Vec<(&str, String)> = unavailable_capabilities_in(&config, Mode::Standalone)
            .into_iter()
            .map(|p| (p.code, p.pointer))
            .collect();
        assert_eq!(
            found,
            [
                (CAPABILITY_UNAVAILABLE, "/spec/credential_sets".to_string()),
                (
                    CAPABILITY_UNAVAILABLE,
                    "/spec/policies/0/credential_set".to_string()
                ),
            ]
        );
        assert!(unavailable_capabilities_in(&config, Mode::Managed).is_empty());
        // The same policy with its mappings in the document needs nothing.
        doc["spec"]["credential_sets"] = serde_json::json!([]);
        doc["spec"]["policies"][0]
            .as_object_mut()
            .unwrap()
            .remove("credential_set");
        doc["spec"]["policies"][0]["mappings"] =
            serde_json::json!([{"san_uri": "spiffe://acme/orders", "consumer": "orders"}]);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        assert!(unavailable_capabilities_in(&config, Mode::Standalone).is_empty());
    }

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
