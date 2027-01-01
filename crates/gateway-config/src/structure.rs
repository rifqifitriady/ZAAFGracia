//! Value constraints from the JSON Schema that serde types cannot express:
//! identifier patterns, string lengths, numeric ranges, array sizes,
//! uniqueness and conditional requirements. Every problem uses code
//! `SCHEMA_VIOLATION`.

use std::collections::HashSet;

use crate::error::{Problem, codes};
use crate::model::*;
use crate::protected::{is_protected_request_header, is_protected_response_header};

/// `allow_empty_tables` is true only for the Kubernetes source (see
/// `CompileContext::allows_empty_tables`); every other source needs at least
/// one backend and one route.
pub(crate) fn check(config: &NativeConfig, allow_empty_tables: bool) -> Vec<Problem> {
    let mut c = Checker::default();
    c.identifier("/metadata/name", &config.metadata.name);
    let spec = &config.spec;

    c.min_items("/spec/listeners", spec.listeners.len(), 1);
    for (i, l) in spec.listeners.iter().enumerate() {
        let p = format!("/spec/listeners/{i}");
        c.identifier(&format!("{p}/id"), &l.id);
        c.length(&format!("{p}/address"), &l.address, 1, 255);
        if l.protocol == ListenerProtocol::Https && l.tls.is_none() {
            c.problem(&format!("{p}/tls"), "required when protocol is HTTPS");
        }
        if let Some(tls) = &l.tls {
            if tls.source().is_none() {
                c.problems.push(Problem::new(
                    codes::INVALID_VALUE,
                    format!("{p}/tls"),
                    "tls takes either certificate_file and private_key_file, or certificate_ref and private_key_ref",
                ));
            }
            if let Some(file) = &tls.certificate_file {
                c.length(&format!("{p}/tls/certificate_file"), file, 1, 512);
            }
            if let Some(file) = &tls.private_key_file {
                c.length(&format!("{p}/tls/private_key_file"), file, 1, 512);
            }
            if let Some(id) = &tls.certificate_ref {
                c.identifier(&format!("{p}/tls/certificate_ref"), id);
            }
            if let Some(id) = &tls.private_key_ref {
                c.identifier(&format!("{p}/tls/private_key_ref"), id);
            }
        }
        if let Some(client_ip) = &l.client_ip {
            check_client_ip(&mut c, &format!("{p}/client_ip"), client_ip);
        }
        c.problems.extend(crate::client_auth::check_listener(i, l));
    }

    c.length("/spec/admin/socket_path", &spec.admin.socket_path, 1, 512);
    c.length(
        "/spec/telemetry/metrics_address",
        &spec.telemetry.metrics_address,
        1,
        512,
    );

    c.range(
        "/spec/limits/max_in_flight",
        spec.limits.max_in_flight,
        1,
        1_000_000,
    );
    c.range(
        "/spec/limits/max_header_bytes",
        spec.limits.max_header_bytes,
        1024,
        1_048_576,
    );
    c.range(
        "/spec/limits/max_body_bytes",
        spec.limits.max_body_bytes,
        0,
        1_073_741_824,
    );

    c.range(
        "/spec/timeouts/connect_ms",
        spec.timeouts.connect_ms,
        1,
        60_000,
    );
    c.range(
        "/spec/timeouts/upstream_header_ms",
        spec.timeouts.upstream_header_ms,
        1,
        300_000,
    );
    c.range(
        "/spec/timeouts/idle_ms",
        spec.timeouts.idle_ms,
        1,
        86_400_000,
    );
    c.range(
        "/spec/timeouts/total_ms",
        spec.timeouts.total_ms,
        0,
        86_400_000,
    );
    if let Some(v) = spec.timeouts.stream_idle_ms {
        c.range("/spec/timeouts/stream_idle_ms", v, 1000, 86_400_000);
    }

    c.min_items(
        "/spec/backends",
        spec.backends.len(),
        usize::from(!allow_empty_tables),
    );
    for (i, b) in spec.backends.iter().enumerate() {
        let p = format!("/spec/backends/{i}");
        c.identifier(&format!("{p}/id"), &b.id);
        c.min_items(&format!("{p}/endpoints"), b.endpoints.len(), 1);
        for (j, e) in b.endpoints.iter().enumerate() {
            c.length(&format!("{p}/endpoints/{j}/address"), &e.address, 1, 255);
            c.range(&format!("{p}/endpoints/{j}/weight"), e.weight, 1, 10_000);
        }
        if b.tls.enabled && b.tls.server_name.is_none() {
            c.problem(
                &format!("{p}/tls/server_name"),
                "required when tls.enabled is true",
            );
        }
        if let Some(name) = &b.tls.server_name {
            c.length(&format!("{p}/tls/server_name"), name, 1, 255);
        }
        if let Some(ca) = &b.tls.ca_file {
            c.length(&format!("{p}/tls/ca_file"), ca, 1, 512);
        }
        if let Some(health) = &b.health {
            check_health(&mut c, &format!("{p}/health"), health);
        }
    }

    c.min_items(
        "/spec/routes",
        spec.routes.len(),
        usize::from(!allow_empty_tables),
    );
    for (i, r) in spec.routes.iter().enumerate() {
        let p = format!("/spec/routes/{i}");
        c.identifier(&format!("{p}/id"), &r.id);
        c.identifier(&format!("{p}/listener_id"), &r.listener_id);
        c.min_items(&format!("{p}/hostnames"), r.hostnames.len(), 1);
        for (j, h) in r.hostnames.iter().enumerate() {
            c.length(&format!("{p}/hostnames/{j}"), h, 1, 255);
        }
        c.min_items(&format!("{p}/matches"), r.matches.len(), 1);
        for (j, m) in r.matches.iter().enumerate() {
            let mp = format!("{p}/matches/{j}");
            if !m.path.value.starts_with('/') {
                c.problem(&format!("{mp}/path/value"), "must start with `/`");
            }
            c.length(&format!("{mp}/path/value"), &m.path.value, 1, 2048);
            c.min_items(&format!("{mp}/methods"), m.methods.len(), 1);
            let mut seen = HashSet::new();
            for (k, method) in m.methods.iter().enumerate() {
                if !seen.insert(*method) {
                    c.problem(&format!("{mp}/methods/{k}"), "methods must be unique");
                }
            }
            for (k, h) in m.headers.iter().enumerate() {
                c.length(&format!("{mp}/headers/{k}/name"), &h.name, 1, 128);
                c.length(&format!("{mp}/headers/{k}/value"), &h.value, 0, 1024);
            }
            for (k, q) in m.query_params.iter().enumerate() {
                c.length(&format!("{mp}/query_params/{k}/name"), &q.name, 1, 128);
                c.length(&format!("{mp}/query_params/{k}/value"), &q.value, 0, 1024);
            }
        }
        c.min_items(
            &format!("{p}/action/backend_refs"),
            r.action.backend_refs.len(),
            1,
        );
        for (j, b) in r.action.backend_refs.iter().enumerate() {
            c.identifier(
                &format!("{p}/action/backend_refs/{j}/backend_id"),
                &b.backend_id,
            );
            c.range(
                &format!("{p}/action/backend_refs/{j}/weight"),
                b.weight,
                1,
                10_000,
            );
        }
        for (j, id) in r.policy_ids.iter().enumerate() {
            c.identifier(&format!("{p}/policy_ids/{j}"), id);
        }
        for (j, id) in r.plugin_ids.iter().enumerate() {
            c.identifier(&format!("{p}/plugin_ids/{j}"), id);
        }
        if let Some(v) = r.total_timeout_ms {
            c.range(&format!("{p}/total_timeout_ms"), v, 0, 86_400_000);
        }
        if let Some(v) = r.max_body_bytes {
            c.range(&format!("{p}/max_body_bytes"), v, 0, 1_073_741_824);
        }
        check_filters(&mut c, &format!("{p}/filters"), &r.filters);
    }

    for (i, policy) in spec.policies.iter().enumerate() {
        let p = format!("/spec/policies/{i}");
        c.identifier(&format!("{p}/id"), policy.id());
        match policy {
            Policy::LocalRateLimit(l) => {
                c.range(
                    &format!("{p}/rate_per_second"),
                    l.rate_per_second,
                    1,
                    1_000_000,
                );
                c.range(&format!("{p}/burst"), l.burst, 1, 1_000_000);
            }
            Policy::Jwt(j) => {
                c.length(&format!("{p}/issuer"), &j.issuer, 1, 512);
                c.length(&format!("{p}/audience"), &j.audience, 1, 512);
                if !j.jwks_url.starts_with("https://") {
                    c.problems.push(Problem::new(
                        codes::INVALID_VALUE,
                        format!("{p}/jwks_url"),
                        "jwks_url must be an https URL",
                    ));
                }
                c.length(&format!("{p}/jwks_url"), &j.jwks_url, 0, 2048);
                c.range(&format!("{p}/refresh_seconds"), j.refresh_seconds, 1, 3600);
                c.range(
                    &format!("{p}/max_stale_seconds"),
                    j.max_stale_seconds,
                    1,
                    86_400,
                );
                c.range(
                    &format!("{p}/clock_skew_seconds"),
                    j.clock_skew_seconds,
                    0,
                    30,
                );
                if let Some(identity) = &j.identity {
                    check_jwt_identity(&mut c, &format!("{p}/identity"), identity);
                }
                if let Some(required) = &j.required_claims {
                    check_required_claims(&mut c, &format!("{p}/required_claims"), required);
                }
            }
            Policy::IpAccess(a) => {
                if a.allow.is_empty() && a.deny.is_empty() {
                    c.problem(&p, "must set allow, deny or both");
                }
                c.cidr_list(&format!("{p}/allow"), &a.allow, 0);
                c.cidr_list(&format!("{p}/deny"), &a.deny, 0);
            }
            Policy::Cors(cors) => check_cors(&mut c, &p, cors),
            Policy::Authorization(a) => check_authorization(&mut c, &p, a),
            Policy::ResponseCache(cache) => check_response_cache(&mut c, &p, cache),
            Policy::ApiKey(k) => c.identifier(&format!("{p}/credential_set"), &k.credential_set),
            Policy::ClientCert(cert) => {
                if let Some(set) = &cert.credential_set {
                    c.identifier(&format!("{p}/credential_set"), set);
                }
                c.problems.extend(crate::client_auth::check_policy(i, cert))
            }
            Policy::Introspection(i) => check_introspection(&mut c, &p, i),
        }
    }

    c.max_items("/spec/credential_sets", spec.credential_sets.len(), 16);
    for (i, set) in spec.credential_sets.iter().enumerate() {
        let p = format!("/spec/credential_sets/{i}");
        c.identifier(&format!("{p}/id"), &set.id);
        c.opt_range(
            &format!("{p}/max_stale_seconds"),
            set.max_stale_seconds,
            120,
            86_400,
        );
        c.opt_range(
            &format!("{p}/stale_grace_seconds"),
            set.stale_grace_seconds,
            0,
            604_800,
        );
    }

    for (i, plugin) in spec.plugins.iter().enumerate() {
        let p = format!("/spec/plugins/{i}");
        c.identifier(&format!("{p}/id"), plugin.id());
        match plugin {
            Plugin::Lua(lua) => c.identifier(&format!("{p}/bundle"), &lua.bundle),
            Plugin::Python(python) => check_python_plugin(&mut c, &p, python),
        }
    }
    for (i, server) in spec.plugin_servers.iter().enumerate() {
        check_plugin_server(&mut c, &format!("/spec/plugin_servers/{i}"), server);
    }
    if let Some(store) = &spec.response_cache_store {
        let p = "/spec/response_cache_store";
        c.opt_range(
            &format!("{p}/max_total_bytes"),
            store.max_total_bytes,
            1_048_576,
            17_179_869_184,
        );
        c.opt_range(
            &format!("{p}/max_entries"),
            store.max_entries,
            16,
            10_000_000,
        );
        c.opt_range(
            &format!("{p}/max_fill_bytes"),
            store.max_fill_bytes,
            65_536,
            17_179_869_184,
        );
        c.opt_range(
            &format!("{p}/fill_timeout_ms"),
            store.fill_timeout_ms,
            200,
            60_000,
        );
    }
    if let Some(root) = &spec.plugin_root {
        c.length("/spec/plugin_root", root, 1, 512);
    }
    if let Some(lua) = &spec.lua_executor {
        c.range("/spec/lua_executor/threads", lua.threads, 1, 64);
        c.range(
            "/spec/lua_executor/queue_capacity",
            lua.queue_capacity,
            1,
            4096,
        );
        c.range(
            "/spec/lua_executor/queue_timeout_ms",
            lua.queue_timeout_ms,
            1,
            1000,
        );
    }
    c.problems
}

/// `backends[].health` (E3): ranges, lengths and patterns. The four
/// cross-field rules live in `compile.rs`.
fn check_health(c: &mut Checker, p: &str, health: &BackendHealth) {
    if health.active.is_none() && health.passive.is_none() {
        c.problem(p, "must set active, passive or both");
    }
    if let Some(a) = &health.active {
        let ap = format!("{p}/active");
        c.opt_range(&format!("{ap}/interval_ms"), a.interval_ms, 1000, 300_000);
        c.opt_range(&format!("{ap}/timeout_ms"), a.timeout_ms, 100, 60_000);
        c.opt_range(
            &format!("{ap}/healthy_threshold"),
            a.healthy_threshold,
            1,
            10,
        );
        c.opt_range(
            &format!("{ap}/unhealthy_threshold"),
            a.unhealthy_threshold,
            1,
            10,
        );
        if let Some(path) = &a.path {
            let pointer = format!("{ap}/path");
            c.length(&pointer, path, 1, 256);
            if !probe_path_ok(path) {
                c.problem(
                    &pointer,
                    "must start with / and contain only visible ASCII characters other than #",
                );
            }
        }
        if let Some(status) = &a.expected_status {
            c.opt_range(&format!("{ap}/expected_status/min"), status.min, 100, 599);
            c.opt_range(&format!("{ap}/expected_status/max"), status.max, 100, 599);
        }
        if let Some(host) = &a.host {
            let pointer = format!("{ap}/host");
            c.length(&pointer, host, 1, 255);
            if !probe_host_ok(host) {
                c.problem(
                    &pointer,
                    "must be a DNS name or IPv4 address with an optional port",
                );
            }
        }
    }
    if let Some(q) = &health.passive {
        let qp = format!("{p}/passive");
        c.opt_range(
            &format!("{qp}/consecutive_failures"),
            q.consecutive_failures,
            1,
            100,
        );
        c.opt_range(&format!("{qp}/ejection_ms"), q.ejection_ms, 1000, 3_600_000);
        c.opt_range(
            &format!("{qp}/max_ejection_ms"),
            q.max_ejection_ms,
            1000,
            3_600_000,
        );
        c.opt_range(
            &format!("{qp}/half_open_requests"),
            q.half_open_requests,
            1,
            100,
        );
    }
    c.opt_range(
        &format!("{p}/max_ejected_percent"),
        health.max_ejected_percent,
        0,
        100,
    );
}

/// `listeners[].client_ip` (E1a).
fn check_client_ip(c: &mut Checker, p: &str, client_ip: &ClientIp) {
    c.cidr_list(
        &format!("{p}/trusted_proxies"),
        &client_ip.trusted_proxies,
        1,
    );
    c.opt_range(&format!("{p}/max_hops"), client_ip.max_hops, 1, 10);
}

/// The serialized `config` of a Python plugin is sent on every call.
pub(crate) const MAX_PLUGIN_CONFIG_BYTES: usize = 8192;
/// Longest `socket_path` (the Unix socket address limit).
pub(crate) const MAX_SOCKET_PATH_BYTES: usize = 100;

/// A Python `plugins[]` entry (C4): references, bounds and header lists. What
/// needs other entries (the server exists, owned headers are not protected,
/// the fail-open conditions) lives in `compile.rs`.
fn check_python_plugin(c: &mut Checker, p: &str, plugin: &PythonPlugin) {
    c.identifier(&format!("{p}/server"), &plugin.server);
    c.identifier(&format!("{p}/plugin"), &plugin.plugin);
    let config_bytes = serde_json::to_vec(&plugin.config).map_or(0, |bytes| bytes.len());
    if config_bytes > MAX_PLUGIN_CONFIG_BYTES {
        c.problem(
            &format!("{p}/config"),
            &format!("must be at most {MAX_PLUGIN_CONFIG_BYTES} bytes when serialized"),
        );
    }
    c.header_names(&format!("{p}/input_headers"), &plugin.input_headers, 0, 32);
    c.header_names(&format!("{p}/owned_headers"), &plugin.owned_headers, 1, 32);
    c.opt_range(&format!("{p}/deadline_ms"), plugin.deadline_ms, 1, 1000);
}

/// A `plugin_servers[]` entry (C4): the socket path shape and every bound.
fn check_plugin_server(c: &mut Checker, p: &str, server: &PluginServer) {
    c.identifier(&format!("{p}/id"), &server.id);
    let path = format!("{p}/socket_path");
    if !server.socket_path.starts_with('/') {
        c.problem(&path, "must be an absolute path");
    }
    if server.socket_path.contains('\0') {
        c.problem(&path, "must not contain a NUL character");
    }
    if server.socket_path.is_empty() || server.socket_path.len() > MAX_SOCKET_PATH_BYTES {
        c.problem(
            &path,
            &format!("length must be between 1 and {MAX_SOCKET_PATH_BYTES} bytes"),
        );
    }
    c.opt_range(&format!("{p}/max_in_flight"), server.max_in_flight, 1, 1024);
    c.opt_range(
        &format!("{p}/queue_capacity"),
        server.queue_capacity,
        0,
        4096,
    );
    c.opt_range(
        &format!("{p}/queue_timeout_ms"),
        server.queue_timeout_ms,
        1,
        1000,
    );
    c.opt_range(
        &format!("{p}/max_request_bytes"),
        server.max_request_bytes,
        1024,
        1_048_576,
    );
    c.opt_range(
        &format!("{p}/max_response_bytes"),
        server.max_response_bytes,
        256,
        1_048_576,
    );
    c.opt_range(
        &format!("{p}/connect_timeout_ms"),
        server.connect_timeout_ms,
        10,
        5000,
    );
    if let Some(circuit) = &server.circuit {
        c.opt_range(
            &format!("{p}/circuit/failure_threshold"),
            circuit.failure_threshold,
            1,
            1000,
        );
        c.opt_range(
            &format!("{p}/circuit/open_ms"),
            circuit.open_ms,
            100,
            600_000,
        );
    }
    c.opt_range(&format!("{p}/peer_uid"), server.peer_uid, 0, 4_294_967_294);
}

/// `jwt.identity` (E2b1): claim names are visible ASCII without spaces, and
/// every list is short, so a token cannot make the identity large.
fn check_jwt_identity(c: &mut Checker, p: &str, identity: &JwtIdentity) {
    if let Some(names) = &identity.scope_claims {
        c.claim_names(&format!("{p}/scope_claims"), names, 0, 4, true);
    }
    if let Some(path) = &identity.role_claim {
        // A path may name the same claim at two levels, so it is not unique.
        c.claim_names(&format!("{p}/role_claim"), path, 1, 4, false);
    }
    if let Some(name) = &identity.tenant_claim {
        c.claim_name(&format!("{p}/tenant_claim"), name);
    }
    c.claim_names(&format!("{p}/claims"), &identity.claims, 0, 8, true);
}

/// `jwt.required_claims`: one to eight entries, each a claim name and one to
/// sixteen values.
fn check_required_claims(c: &mut Checker, p: &str, required: &[ClaimMatch]) {
    c.min_items(p, required.len(), 1);
    c.max_items(p, required.len(), 8);
    for (k, claim) in required.iter().enumerate() {
        c.claim_name(&format!("{p}/{k}/name"), &claim.name);
        c.values(&format!("{p}/{k}/one_of"), &claim.one_of, 1, 16);
    }
}

/// `kind: introspection` (spec 6.3): every number is inside the range of the
/// spec table. An endpoint that is not an `https://` URL is `INVALID_VALUE`
/// (spec 11.2); whether it also has a DNS host, and no user info or fragment,
/// is a compile check (`compile.rs`), like `jwks_url`.
fn check_introspection(c: &mut Checker, p: &str, i: &IntrospectionPolicy) {
    if !i.endpoint.starts_with("https://") {
        c.problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{p}/endpoint"),
            "endpoint must be an https URL",
        ));
    }
    c.length(&format!("{p}/endpoint"), &i.endpoint, 0, 2048);
    if let Some(ca) = &i.ca_file {
        c.length(&format!("{p}/ca_file"), ca, 1, 512);
    }
    c.length(&format!("{p}/issuer"), &i.issuer, 1, 512);
    c.length(&format!("{p}/audience"), &i.audience, 1, 512);
    match &i.client_auth {
        IntrospectionClientAuth::ClientSecretBasic {
            client_id,
            client_secret_ref,
        } => {
            c.claim_name(&format!("{p}/client_auth/client_id"), client_id);
            c.identifier(
                &format!("{p}/client_auth/client_secret_ref"),
                client_secret_ref,
            );
        }
        IntrospectionClientAuth::Bearer { token_ref } => {
            c.identifier(&format!("{p}/client_auth/token_ref"), token_ref);
        }
    }
    c.opt_range(&format!("{p}/timeout_ms"), i.timeout_ms, 100, 5000);
    c.opt_range(
        &format!("{p}/cache_ttl_seconds"),
        i.cache_ttl_seconds,
        0,
        300,
    );
    c.opt_range(
        &format!("{p}/negative_cache_seconds"),
        i.negative_cache_seconds,
        0,
        60,
    );
    c.opt_range(
        &format!("{p}/max_cache_entries"),
        i.max_cache_entries,
        100,
        100_000,
    );
    c.opt_range(&format!("{p}/max_in_flight"), i.max_in_flight, 1, 256);
    c.opt_range(
        &format!("{p}/miss_limit_per_ip"),
        i.miss_limit_per_ip,
        1,
        1000,
    );
    if let Some(identity) = &i.identity {
        check_jwt_identity(c, &format!("{p}/identity"), identity);
    }
    if let Some(required) = &i.required_claims {
        check_required_claims(c, &format!("{p}/required_claims"), required);
    }
}

/// `kind: authorization` (E2b1). A policy that sets nothing would allow
/// everything under a name that suggests a control, so an empty policy and
/// an empty side are refused. Values are visible ASCII, as the identity
/// holds them; `consumers_any` entries are checked against the consumer
/// grammar in `compile.rs`.
fn check_authorization(c: &mut Checker, p: &str, a: &AuthorizationPolicy) {
    if a.require.is_none() && a.deny.is_none() {
        c.problem(p, "must set require, deny or both");
    }
    for (side, rule) in [("require", &a.require), ("deny", &a.deny)] {
        let Some(rule) = rule else { continue };
        let rp = format!("{p}/{side}");
        if rule.scopes_all.is_none()
            && rule.scopes_any.is_none()
            && rule.roles_any.is_none()
            && rule.tenants_any.is_none()
            && rule.consumers_any.is_none()
            && rule.claims.is_none()
        {
            c.problem(&rp, "must set at least one condition");
        }
        for (field, list) in [
            ("scopes_all", &rule.scopes_all),
            ("scopes_any", &rule.scopes_any),
            ("roles_any", &rule.roles_any),
            ("tenants_any", &rule.tenants_any),
            ("consumers_any", &rule.consumers_any),
        ] {
            if let Some(values) = list {
                c.values(&format!("{rp}/{field}"), values, 1, 32);
            }
        }
        if let Some(claims) = &rule.claims {
            let cp = format!("{rp}/claims");
            c.min_items(&cp, claims.len(), 1);
            c.max_items(&cp, claims.len(), 8);
            for (k, claim) in claims.iter().enumerate() {
                c.claim_name(&format!("{cp}/{k}/name"), &claim.name);
                c.values(&format!("{cp}/{k}/one_of"), &claim.one_of, 1, 16);
            }
        }
    }
}

/// `kind: cors` (E1a). Origin grammar and the `*` rules live in `compile.rs`.
fn check_cors(c: &mut Checker, p: &str, cors: &CorsPolicy) {
    let origins = format!("{p}/allow_origins");
    c.min_items(&origins, cors.allow_origins.len(), 1);
    c.max_items(&origins, cors.allow_origins.len(), 100);
    for (j, origin) in cors.allow_origins.iter().enumerate() {
        c.length(&format!("{origins}/{j}"), origin, 1, 300);
    }
    let methods = format!("{p}/allow_methods");
    c.min_items(&methods, cors.allow_methods.len(), 1);
    c.unique(&methods, &cors.allow_methods);
    for field in ["allow_headers", "expose_headers"] {
        let names = if field == "allow_headers" {
            &cors.allow_headers
        } else {
            &cors.expose_headers
        };
        c.header_names(&format!("{p}/{field}"), names, 0, 64);
    }
    c.opt_range(
        &format!("{p}/max_age_seconds"),
        cors.max_age_seconds,
        0,
        86_400,
    );
}

/// `kind: response_cache` (E4): ranges, counts and header-name shapes. The
/// cross-field rules live in `response_cache.rs`.
fn check_response_cache(c: &mut Checker, p: &str, cache: &ResponseCachePolicy) {
    if let Some(ttl) = &cache.ttl {
        c.opt_range(
            &format!("{p}/ttl/default_seconds"),
            ttl.default_seconds,
            1,
            86_400,
        );
        c.opt_range(&format!("{p}/ttl/max_seconds"), ttl.max_seconds, 1, 86_400);
        c.opt_range(
            &format!("{p}/ttl/negative_max_seconds"),
            ttl.negative_max_seconds,
            0,
            3_600,
        );
    }
    c.opt_range(
        &format!("{p}/max_body_bytes"),
        cache.max_body_bytes,
        1,
        67_108_864,
    );
    c.opt_range(
        &format!("{p}/max_head_bytes"),
        cache.max_head_bytes,
        1024,
        65_536,
    );
    c.opt_range(
        &format!("{p}/max_bytes"),
        cache.max_bytes,
        1_048_576,
        17_179_869_184,
    );
    c.opt_range(&format!("{p}/revision"), cache.revision, 0, 2_147_483_647);
    c.header_names(&format!("{p}/vary"), &cache.vary, 0, 8);
    c.header_names(
        &format!("{p}/ignore_request_headers"),
        &cache.ignore_request_headers,
        0,
        16,
    );
    c.header_names(
        &format!("{p}/bypass_request_headers"),
        &cache.bypass_request_headers,
        0,
        16,
    );
    // Query parameter names are matched byte for byte against the undecoded
    // query, so they follow the same character rule as the route filters (the
    // schema's `queryName`): a name with `=` could never match.
    let params = format!("{p}/bypass_query_params");
    c.max_items(&params, cache.bypass_query_params.len(), 16);
    for (j, name) in cache.bypass_query_params.iter().enumerate() {
        check_query_name(c, &format!("{params}/{j}"), name);
    }
    c.unique(&params, &cache.bypass_query_params);
}

/// Route `filters` (E1b): counts, lengths, patterns, protected names and
/// the "something to do" rules. Value bytes and path rules are semantic
/// (`filters.rs`).
fn check_filters(c: &mut Checker, p: &str, filters: &[RouteFilter]) {
    c.max_items(p, filters.len(), 4);
    for (k, filter) in filters.iter().enumerate() {
        let fp = format!("{p}/{k}");
        match filter {
            RouteFilter::UrlRewrite(rewrite) => {
                if rewrite.hostname.is_none() && rewrite.path.is_none() {
                    c.problem(&fp, "must set hostname, path or both");
                }
                if let Some(host) = &rewrite.hostname {
                    c.length(&format!("{fp}/hostname"), host, 1, 255);
                }
                if let Some(path) = &rewrite.path {
                    c.length(&format!("{fp}/path/value"), &path.value, 1, 1024);
                }
            }
            RouteFilter::RequestHeaderModifier(m) => {
                check_operation_count(c, &fp, m.set.len() + m.add.len() + m.remove.len());
                check_header_operations(c, &fp, m, is_protected_request_header);
            }
            RouteFilter::ResponseHeaderModifier(m) => {
                check_operation_count(c, &fp, m.set.len() + m.add.len() + m.remove.len());
                check_header_operations(c, &fp, m, is_protected_response_header);
            }
            RouteFilter::RequestQueryModifier(m) => {
                check_operation_count(c, &fp, m.set.len() + m.add.len() + m.remove.len());
                for (op, list) in [("set", &m.set), ("add", &m.add)] {
                    for (j, entry) in list.iter().enumerate() {
                        check_query_name(c, &format!("{fp}/{op}/{j}/name"), &entry.name);
                        c.length(&format!("{fp}/{op}/{j}/value"), &entry.value, 0, 1024);
                        if !query_value_ok(&entry.value) {
                            c.problem(
                                &format!("{fp}/{op}/{j}/value"),
                                "must be a percent-encoded query value: visible ASCII without &, #, \", < or >",
                            );
                        }
                    }
                }
                for (j, name) in m.remove.iter().enumerate() {
                    check_query_name(c, &format!("{fp}/remove/{j}"), name);
                }
            }
        }
    }
}

fn check_operation_count(c: &mut Checker, fp: &str, count: usize) {
    if count == 0 {
        c.problem(fp, "must set at least one operation");
    } else if count > 16 {
        c.problem(fp, "must contain at most 16 operations");
    }
}

/// Names: lowercase tokens that the gateway does not own; values: at most
/// 4096 characters (the byte rules are semantic).
fn check_header_operations(
    c: &mut Checker,
    fp: &str,
    modifier: &HeaderModifier,
    protected: fn(&str) -> bool,
) {
    let name = |c: &mut Checker, pointer: String, name: &str| {
        if !header_name_ok(name) {
            c.problem(&pointer, "must be a lowercase HTTP header name");
        } else if protected(name) {
            c.problem(&pointer, "is managed by the gateway and cannot be modified");
        }
    };
    for (op, list) in [("set", &modifier.set), ("add", &modifier.add)] {
        for (j, entry) in list.iter().enumerate() {
            name(c, format!("{fp}/{op}/{j}/name"), &entry.name);
            c.length(&format!("{fp}/{op}/{j}/value"), &entry.value, 0, 4096);
        }
    }
    for (j, n) in modifier.remove.iter().enumerate() {
        name(c, format!("{fp}/remove/{j}"), n);
    }
}

fn check_query_name(c: &mut Checker, pointer: &str, name: &str) {
    c.length(pointer, name, 1, 128);
    if !query_name_ok(name) {
        c.problem(
            pointer,
            "must be a percent-encoded query name: visible ASCII without &, =, #, \", < or >",
        );
    }
}

/// Visible ASCII; `&`, `=`, `#`, `"`, `<` and `>` would split or end the
/// pair, or be refused by the `http` crate's URI parser.
fn query_name_ok(name: &str) -> bool {
    name.bytes()
        .all(|b| (0x21..=0x7e).contains(&b) && !b"&=#\"<>".contains(&b))
}

fn query_value_ok(value: &str) -> bool {
    value
        .bytes()
        .all(|b| (0x21..=0x7e).contains(&b) && !b"&#\"<>".contains(&b))
}

/// `$defs/cidr`: `^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$`, 2 to 49 characters.
fn cidr_shape_ok(value: &str) -> bool {
    let (address, prefix) = match value.split_once('/') {
        Some((address, prefix)) => (address, Some(prefix)),
        None => (value, None),
    };
    (2..=49).contains(&value.len())
        && !address.is_empty()
        && address
            .bytes()
            .all(|b| b.is_ascii_hexdigit() || b == b':' || b == b'.')
        && prefix
            .is_none_or(|p| (1..=3).contains(&p.len()) && p.bytes().all(|b| b.is_ascii_digit()))
}

/// The E1 header-name rule: a lowercase RFC 9110 token of 1 to 128 bytes,
/// `^[a-z0-9!#$%&'*+.^_`|~-]{1,128}$`.
pub(crate) fn header_name_ok(name: &str) -> bool {
    (1..=128).contains(&name.len())
        && name.bytes().all(|b| {
            b.is_ascii_lowercase() || b.is_ascii_digit() || b"!#$%&'*+.^_`|~-".contains(&b)
        })
}

/// `$defs/claimName`: `^[!-~]{1,128}$`.
pub(crate) fn claim_name_ok(name: &str) -> bool {
    (1..=128).contains(&name.len()) && name.bytes().all(|b| (b'!'..=b'~').contains(&b))
}

/// `^/[!-"$-~]{0,255}$` without the length: `/`, then visible ASCII other
/// than `#`.
fn probe_path_ok(path: &str) -> bool {
    path.starts_with('/')
        && path
            .bytes()
            .all(|b| (b'!'..=b'~').contains(&b) && b != b'#')
}

/// `^[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?$`.
fn probe_host_ok(host: &str) -> bool {
    let (name, port) = match host.split_once(':') {
        Some((name, port)) => (name, Some(port)),
        None => (host, None),
    };
    let name_ok = (1..=253).contains(&name.len())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-');
    let port_ok =
        port.is_none_or(|p| (1..=5).contains(&p.len()) && p.bytes().all(|b| b.is_ascii_digit()));
    name_ok && port_ok
}

#[derive(Default)]
struct Checker {
    problems: Vec<Problem>,
}

impl Checker {
    fn problem(&mut self, pointer: &str, message: &str) {
        self.problems
            .push(Problem::new(codes::SCHEMA_VIOLATION, pointer, message));
    }

    /// `^[a-z][a-z0-9-]{0,62}$`
    fn identifier(&mut self, pointer: &str, value: &str) {
        let bytes = value.as_bytes();
        let ok = !bytes.is_empty()
            && bytes.len() <= 63
            && bytes[0].is_ascii_lowercase()
            && bytes[1..]
                .iter()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || *b == b'-');
        if !ok {
            self.problem(
                pointer,
                "must match ^[a-z][a-z0-9-]{0,62}$ (lowercase letter, then up to 62 lowercase letters, digits or hyphens)",
            );
        }
    }

    /// Length in Unicode scalar values, as JSON Schema counts it.
    fn length(&mut self, pointer: &str, value: &str, min: usize, max: usize) {
        let len = value.chars().count();
        if len < min || len > max {
            self.problem(pointer, &format!("length must be between {min} and {max}"));
        }
    }

    fn range(&mut self, pointer: &str, value: u64, min: u64, max: u64) {
        if value < min || value > max {
            self.problem(pointer, &format!("must be between {min} and {max}"));
        }
    }

    fn opt_range(&mut self, pointer: &str, value: Option<u64>, min: u64, max: u64) {
        if let Some(value) = value {
            self.range(pointer, value, min, max);
        }
    }

    fn min_items(&mut self, pointer: &str, len: usize, min: usize) {
        if len < min {
            self.problem(pointer, &format!("must contain at least {min} item(s)"));
        }
    }

    fn max_items(&mut self, pointer: &str, len: usize, max: usize) {
        if len > max {
            self.problem(pointer, &format!("must contain at most {max} item(s)"));
        }
    }

    /// Each repeated item is reported at its own index.
    fn unique<T: Eq + std::hash::Hash>(&mut self, pointer: &str, items: &[T]) {
        let mut seen = HashSet::new();
        for (k, item) in items.iter().enumerate() {
            if !seen.insert(item) {
                self.problem(&format!("{pointer}/{k}"), "items must be unique");
            }
        }
    }

    /// An address list: `min` to 1000 entries, each a `$defs/cidr` string.
    fn cidr_list(&mut self, pointer: &str, entries: &[String], min: usize) {
        self.min_items(pointer, entries.len(), min);
        self.max_items(pointer, entries.len(), 1000);
        for (j, entry) in entries.iter().enumerate() {
            if !cidr_shape_ok(entry) {
                self.problem(&format!("{pointer}/{j}"), crate::cidr::NOT_A_RANGE);
            }
        }
    }

    /// A list of `min` to `max` unique lowercase header names, none of them
    /// the `*` wildcard (section 6.2 of
    /// `docs/design/specs/2026-12-16-python-plugin-c4-design.md`). `*` is
    /// a token, but a CORS wildcard reads wider than it acts (section 3.1 of
    /// `docs/design/specs/2026-12-15-edge-policies-e1-design.md`), so
    /// CORS lists share this check.
    fn header_names(&mut self, pointer: &str, names: &[String], min: usize, max: usize) {
        self.min_items(pointer, names.len(), min);
        self.max_items(pointer, names.len(), max);
        for (j, name) in names.iter().enumerate() {
            if name == "*" {
                self.problem(
                    &format!("{pointer}/{j}"),
                    "* is not supported; list the header names",
                );
            } else {
                self.header_name(&format!("{pointer}/{j}"), name);
            }
        }
        self.unique(pointer, names);
    }

    /// `$defs/claimName`: `^[!-~]{1,128}$`, visible ASCII without spaces.
    fn claim_name(&mut self, pointer: &str, name: &str) {
        if !claim_name_ok(name) {
            self.problem(
                pointer,
                "must be 1 to 128 visible ASCII characters without spaces",
            );
        }
    }

    /// `min` to `max` unique values of 1 to 128 visible ASCII characters
    /// (`$defs/claimName` is the same grammar).
    fn values(&mut self, pointer: &str, values: &[String], min: usize, max: usize) {
        self.claim_names(pointer, values, min, max, true);
    }

    /// `min` to `max` claim names; `unique` for a list, not for a path.
    fn claim_names(
        &mut self,
        pointer: &str,
        names: &[String],
        min: usize,
        max: usize,
        unique: bool,
    ) {
        self.min_items(pointer, names.len(), min);
        self.max_items(pointer, names.len(), max);
        for (j, name) in names.iter().enumerate() {
            self.claim_name(&format!("{pointer}/{j}"), name);
        }
        if unique {
            self.unique(pointer, names);
        }
    }

    fn header_name(&mut self, pointer: &str, name: &str) {
        if !header_name_ok(name) {
            self.problem(pointer, "must be a lowercase HTTP header name");
        }
    }
}
