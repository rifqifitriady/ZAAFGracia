mod common;

use gateway_config::{
    AllowedOrigins, CompileContext, CompiledPathRewrite, ConfigError, ForwardedHeader, PathRule,
    codes, compile_config, parse_config,
};
use serde_json::{Value, json};

fn compile(doc: &Value) -> Result<gateway_config::CompiledConfig, ConfigError> {
    let native = parse_config(&common::bytes(doc)).expect("document must parse");
    compile_config(native, &CompileContext::standalone())
}

fn codes_and_pointers(err: ConfigError) -> Vec<(&'static str, String)> {
    err.problems
        .into_iter()
        .map(|p| (p.code, p.pointer))
        .collect()
}

#[test]
fn compiles_minimal_config() {
    let compiled = compile(&common::minimal()).unwrap();
    assert_eq!(compiled.name, "test");
    assert_eq!(compiled.listeners[0].address.to_string(), "127.0.0.1:8080");
    assert_eq!(
        compiled.backends[0].endpoints[0].authority(),
        "127.0.0.1:9000"
    );
    let route = &compiled.routes[0];
    assert_eq!(route.hostnames, ["api.localhost"]);
    assert_eq!(route.matches[0].path, PathRule::Prefix("/api".into()));
    assert_eq!(route.backend_refs[0].backend_index, 0);
}

#[test]
fn compiles_every_shipped_example() {
    for name in [
        "gateway.json",
        "gateway-jwt.json",
        "gateway-lua.json",
        "gateway-edge.json",
        "gateway-versioning.json",
    ] {
        let path = format!(
            "{}/../../examples/standalone/{name}",
            env!("CARGO_MANIFEST_DIR")
        );
        let native = parse_config(&std::fs::read(path).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone())
            .unwrap_or_else(|e| panic!("{name}: {e}"));
    }
}

#[test]
fn rejects_duplicate_ids_at_second_occurrence() {
    let mut doc = common::minimal();
    let backend = doc["spec"]["backends"][0].clone();
    doc["spec"]["backends"]
        .as_array_mut()
        .unwrap()
        .push(backend);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [(codes::DUPLICATE_ID, "/spec/backends/1/id".to_string())]
    );
}

#[test]
fn rejects_unknown_references() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["listener_id"] = json!("other");
    doc["spec"]["routes"][0]["action"]["backend_refs"][0]["backend_id"] = json!("missing");
    doc["spec"]["routes"][0]["policy_ids"] = json!(["nope"]);
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["nada"]);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [
            (
                codes::UNKNOWN_REFERENCE,
                "/spec/routes/0/listener_id".to_string()
            ),
            (
                codes::UNKNOWN_REFERENCE,
                "/spec/routes/0/action/backend_refs/0/backend_id".to_string()
            ),
            (
                codes::UNKNOWN_REFERENCE,
                "/spec/routes/0/policy_ids/0".to_string()
            ),
            (
                codes::UNKNOWN_REFERENCE,
                "/spec/routes/0/plugin_ids/0".to_string()
            ),
        ]
    );
}

#[test]
fn rejects_policy_listed_twice() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([{
        "id": "limit", "kind": "local_rate_limit", "rate_per_second": 1, "burst": 1, "key": "client_ip"
    }]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["limit", "limit"]);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [(
            codes::DUPLICATE_REFERENCE,
            "/spec/routes/0/policy_ids/1".to_string()
        )]
    );
}

#[test]
fn rejects_backend_listed_twice_on_a_route() {
    // E3: a route tries each backend at most once per request, so a repeat
    // is refused rather than merged.
    let mut doc = common::minimal();
    let backend = doc["spec"]["routes"][0]["action"]["backend_refs"][0]["backend_id"].clone();
    doc["spec"]["routes"][0]["action"]["backend_refs"] = json!([
        { "backend_id": backend, "weight": 1 },
        { "backend_id": backend, "weight": 2 }
    ]);
    let error = compile(&doc).unwrap_err();
    assert_eq!(
        error.problems[0].message,
        "backend is listed more than once"
    );
    assert_eq!(
        codes_and_pointers(error),
        [(
            codes::DUPLICATE_REFERENCE,
            "/spec/routes/0/action/backend_refs/1/backend_id".to_string()
        )]
    );
}

#[test]
fn rejects_bad_listener_address_and_conflicts() {
    let mut doc = common::minimal();
    let mut second = doc["spec"]["listeners"][0].clone();
    second["id"] = json!("http-2");
    doc["spec"]["listeners"]
        .as_array_mut()
        .unwrap()
        .push(second);
    let mut third = doc["spec"]["listeners"][0].clone();
    third["id"] = json!("http-3");
    third["address"] = json!("localhost:8080");
    doc["spec"]["listeners"].as_array_mut().unwrap().push(third);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [
            (
                codes::ADDRESS_CONFLICT,
                "/spec/listeners/1/address".to_string()
            ),
            (
                codes::INVALID_ADDRESS,
                "/spec/listeners/2/address".to_string()
            ),
        ]
    );
}

#[test]
fn rejects_listener_port_zero() {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["address"] = json!("127.0.0.1:0");
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [(
            codes::INVALID_ADDRESS,
            "/spec/listeners/0/address".to_string()
        )]
    );
}

#[test]
fn rejects_bad_endpoint_address() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["endpoints"][0]["address"] = json!("http://127.0.0.1:9000");
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [(
            codes::INVALID_ADDRESS,
            "/spec/backends/0/endpoints/0/address".to_string()
        )]
    );
}

#[test]
fn rejects_wildcard_and_port_hostnames() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["hostnames"] =
        json!(["*.example.com", "api.localhost:8080", "Ok.Example.COM."]);
    let err = compile(&doc).unwrap_err();
    assert_eq!(
        codes_and_pointers(err),
        [
            (
                codes::INVALID_HOSTNAME,
                "/spec/routes/0/hostnames/0".to_string()
            ),
            (
                codes::INVALID_HOSTNAME,
                "/spec/routes/0/hostnames/1".to_string()
            ),
        ]
    );
}

#[test]
fn normalises_hostnames_and_prefixes() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["hostnames"] = json!(["Ok.Example.COM."]);
    doc["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/api/");
    let compiled = compile(&doc).unwrap();
    assert_eq!(compiled.routes[0].hostnames, ["ok.example.com"]);
    assert_eq!(
        compiled.routes[0].matches[0].path,
        PathRule::Prefix("/api".into())
    );
}

#[test]
fn root_prefix_stays_root() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/");
    let compiled = compile(&doc).unwrap();
    assert_eq!(
        compiled.routes[0].matches[0].path,
        PathRule::Prefix("/".into())
    );
}

#[test]
fn rejects_unsafe_match_predicates() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/api?x=1");
    doc["spec"]["routes"][0]["matches"][0]["headers"] =
        json!([{ "name": "x version", "value": "a\r\nb" }]);
    doc["spec"]["routes"][0]["matches"][0]["query_params"] =
        json!([{ "name": "a=b", "value": "c&d" }]);
    let m = "/spec/routes/0/matches/0";
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [
            (codes::INVALID_MATCH, format!("{m}/path/value")),
            (codes::INVALID_MATCH, format!("{m}/headers/0/name")),
            (codes::INVALID_MATCH, format!("{m}/headers/0/value")),
            (codes::INVALID_MATCH, format!("{m}/query_params/0/name")),
            (codes::INVALID_MATCH, format!("{m}/query_params/0/value")),
        ]
    );
}

#[test]
fn plugins_require_root_and_executor() {
    let mut doc = common::minimal();
    doc["spec"]["plugins"] = json!([{ "id": "p", "bundle": "add-header", "config": {} }]);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [
            (codes::MISSING_DEPENDENCY, "/spec/plugin_root".to_string()),
            (codes::MISSING_DEPENDENCY, "/spec/lua_executor".to_string()),
        ]
    );
}

#[test]
fn precedence_order_is_exact_then_longer_path_then_predicates_then_config_order() {
    let mut doc = common::minimal();
    let base = doc["spec"]["routes"][0].clone();
    let route = |id: &str, path_type: &str, path: &str, headers: Value| {
        let mut r = base.clone();
        r["id"] = json!(id);
        r["matches"] = json!([{
            "path": { "type": path_type, "value": path },
            "methods": ["GET"],
            "headers": headers
        }]);
        r
    };
    doc["spec"]["routes"] = json!([
        route("short", "PathPrefix", "/api", json!([])),
        route("exact", "Exact", "/api/x", json!([])),
        route("long", "PathPrefix", "/api/x", json!([])),
        route(
            "short-header",
            "PathPrefix",
            "/api",
            json!([{ "name": "x-v", "value": "2" }])
        ),
        route("short-again", "PathPrefix", "/api", json!([])),
    ]);
    let compiled = compile(&doc).unwrap();
    let ids: Vec<&str> = compiled
        .order
        .iter()
        .map(|&(r, _)| compiled.routes[r].id.as_str())
        .collect();
    assert_eq!(
        ids,
        ["exact", "long", "short-header", "short", "short-again"]
    );
}

#[test]
fn https_listener_keeps_its_tls_files() {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "/etc/gw/cert.pem", "private_key_file": "/etc/gw/key.pem" });
    let compiled = compile(&doc).unwrap();
    let tls = compiled.listeners[0].tls.as_ref().unwrap();
    assert_eq!(tls.certificate_file, "/etc/gw/cert.pem");
    assert_eq!(tls.private_key_file, "/etc/gw/key.pem");
}

#[test]
fn http_listener_has_no_tls_even_with_a_tls_block() {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "c.pem", "private_key_file": "k.pem" });
    assert!(compile(&doc).unwrap().listeners[0].tls.is_none());
}

#[test]
fn backend_tls_compiles_lowercase_server_name_and_ca_file() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["tls"] =
        json!({ "enabled": true, "server_name": "Echo.Internal", "ca_file": "/etc/gw/ca.pem" });
    let compiled = compile(&doc).unwrap();
    assert_eq!(
        compiled.backends[0].tls,
        Some(gateway_config::CompiledBackendTls {
            server_name: "echo.internal".into(),
            ca_file: Some("/etc/gw/ca.pem".into()),
        })
    );
}

#[test]
fn disabled_backend_tls_compiles_to_none() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["tls"] = json!({ "enabled": false, "server_name": "echo.internal" });
    assert_eq!(compile(&doc).unwrap().backends[0].tls, None);
}

#[test]
fn backend_server_name_must_be_a_dns_name() {
    for name in [
        "echo.internal:443",
        "*.internal",
        "bad_name.internal",
        "[::1]",
        "10.0.0.1",
        "127.1",
        "0x7f.1",
        "2130706433",
    ] {
        let mut doc = common::minimal();
        doc["spec"]["backends"][0]["tls"] = json!({ "enabled": true, "server_name": name });
        let err = compile(&doc).unwrap_err();
        assert_eq!(
            codes_and_pointers(err.clone()),
            [(
                codes::INVALID_HOSTNAME,
                "/spec/backends/0/tls/server_name".to_string()
            )],
            "{name}"
        );
        assert!(!err.problems[0].message.contains(name), "{name}");
    }
}

fn jwt_policy(id: &str) -> Value {
    json!({
        "id": id, "kind": "jwt", "algorithm": "RS256",
        "issuer": "https://issuer.example.test", "audience": "orders",
        "jwks_url": "https://issuer.example.test/.well-known/jwks.json",
        "refresh_seconds": 300, "max_stale_seconds": 900, "clock_skew_seconds": 30
    })
}

fn limit_policy(id: &str, key: &str) -> Value {
    json!({ "id": id, "kind": "local_rate_limit", "rate_per_second": 10, "burst": 20, "key": key })
}

#[test]
fn route_may_bind_one_jwt_policy_and_limits() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([jwt_policy("jwt"), limit_policy("by-sub", "jwt_subject")]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["by-sub", "jwt"]);
    compile(&doc).unwrap();
}

#[test]
fn route_binding_two_jwt_policies_is_rejected() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([jwt_policy("a"), jwt_policy("b")]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["a", "b"]);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [(
            codes::CONFLICTING_POLICIES,
            "/spec/routes/0/policy_ids".to_string()
        )]
    );
}

#[test]
fn jwt_subject_limit_needs_a_jwt_policy_on_the_route() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([jwt_policy("jwt"), limit_policy("by-sub", "jwt_subject")]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["by-sub"]);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [(
            codes::MISSING_DEPENDENCY,
            "/spec/routes/0/policy_ids/0".to_string()
        )]
    );
}

#[test]
fn a_policy_listed_twice_is_reported_once() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([jwt_policy("jwt")]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["jwt", "jwt"]);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [(
            codes::DUPLICATE_REFERENCE,
            "/spec/routes/0/policy_ids/1".to_string()
        )]
    );
    doc["spec"]["policies"] = json!([limit_policy("by-sub", "jwt_subject")]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["by-sub", "by-sub"]);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [
            (
                codes::DUPLICATE_REFERENCE,
                "/spec/routes/0/policy_ids/1".to_string()
            ),
            (
                codes::MISSING_DEPENDENCY,
                "/spec/routes/0/policy_ids/0".to_string()
            ),
        ]
    );
}

#[test]
fn jwks_url_must_be_https_with_a_dns_host() {
    for bad in [
        "https://10.0.0.1/jwks",
        "https://[::1]/jwks",
        "https://[::1]:443/jwks",
        "https://user@issuer.example.test/jwks",
        "https://@issuer.example.test/jwks",
        "https://issuer.example.test/jwks#frag",
        "https://issuer.example.test:0/jwks",
        "https://issuer.example.test:99999/jwks",
        "https://issuer.example.test:/jwks",
        "https://issuer.example.test:+443/jwks",
        "https://issuer.example.test:-1/jwks",
        "https://issuer.example.test: 443/jwks",
        "https://*.example.test/jwks",
        "https:///jwks",
        "https://:443/jwks",
        // Hosts that resolvers read as IPv4 addresses.
        "https://127.1/jwks",
        "https://2130706433/jwks",
        "https://0x7f.1/jwks",
        "https://0x7f000001/jwks",
        "https://0177.0.0.1/jwks",
        "https://127.0.0.1./jwks",
        "https://idp.0x/jwks",
        // Non-ASCII anywhere, the path and query included.
        "https://issuer.example.test/jwks/\u{fc}",
        "https://issuer.example.test/jwks?tenant=\u{e9}",
        "https://b\u{fc}cher.example.test/jwks",
    ] {
        let mut doc = common::minimal();
        let mut policy = jwt_policy("jwt");
        policy["jwks_url"] = json!(bad);
        doc["spec"]["policies"] = json!([policy]);
        let err = compile(&doc).unwrap_err();
        assert_eq!(
            codes_and_pointers(err.clone()),
            [(
                codes::INVALID_VALUE,
                "/spec/policies/0/jwks_url".to_string()
            )],
            "{bad}"
        );
        assert!(!err.problems[0].message.contains(bad), "{bad}");
    }
}

#[test]
fn jwks_url_parts() {
    use gateway_config::{JwksUrl, parse_jwks_url};
    assert_eq!(
        parse_jwks_url("https://Issuer.Example.Test/.well-known/jwks.json"),
        Some(JwksUrl {
            host: "issuer.example.test".into(),
            port: 443,
            path_and_query: "/.well-known/jwks.json".into()
        })
    );
    assert_eq!(
        parse_jwks_url("https://localhost:8443"),
        Some(JwksUrl {
            host: "localhost".into(),
            port: 8443,
            path_and_query: "/".into()
        })
    );
    assert_eq!(
        parse_jwks_url("https://idp.test?tenant=a").map(|u| u.path_and_query),
        Some("/?tenant=a".into())
    );
    assert_eq!(parse_jwks_url("http://idp.test/jwks"), None);
    assert_eq!(parse_jwks_url("HTTPS://idp.test/jwks"), None);
    assert_eq!(parse_jwks_url("https://idp.test:+443/jwks"), None);
    // Numeric labels other than the last are ordinary DNS names.
    assert_eq!(
        parse_jwks_url("https://1.0x2.idp.test/jwks").map(|u| u.host),
        Some("1.0x2.idp.test".into())
    );
}

fn with_health(health: Value) -> Value {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["health"] = health;
    doc
}

#[test]
fn health_defaults_are_resolved_and_the_probe_host_lowercased() {
    let compiled = compile(&with_health(json!({
        "active": { "path": "/healthz", "host": "API.Internal:8443" },
        "passive": {}
    })))
    .unwrap();
    let health = compiled.backends[0].health.as_ref().unwrap();
    let active = health.active.as_ref().unwrap();
    assert_eq!(
        (
            active.interval_ms,
            active.timeout_ms,
            active.healthy_threshold,
            active.unhealthy_threshold
        ),
        (5_000, 1_000, 2, 3)
    );
    assert_eq!((active.status_min, active.status_max), (200, 399));
    assert_eq!(active.path.as_deref(), Some("/healthz"));
    assert_eq!(active.host.as_deref(), Some("api.internal:8443"));
    let passive = health.passive.as_ref().unwrap();
    assert_eq!(
        (
            passive.consecutive_failures,
            passive.ejection_ms,
            passive.max_ejection_ms,
            passive.half_open_requests
        ),
        (5, 30_000, 300_000, 1)
    );
    assert_eq!(health.max_ejected_percent, 100);

    let passive_only = compile(&with_health(json!({ "passive": {} }))).unwrap();
    assert_eq!(
        passive_only.backends[0].health.as_ref().unwrap().active,
        None
    );
    assert!(
        compile(&common::minimal()).unwrap().backends[0]
            .health
            .is_none()
    );
}

#[test]
fn endpoints_keep_their_address_as_written() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["endpoints"][0]["address"] = json!("Echo.Internal:9000");
    let compiled = compile(&doc).unwrap();
    let endpoint = &compiled.backends[0].endpoints[0];
    assert_eq!(endpoint.address, "Echo.Internal:9000");
    assert_eq!(endpoint.host, "echo.internal");
}

#[test]
fn health_cross_field_errors() {
    let cases = [
        (
            json!({ "active": { "timeout_ms": 6000 } }),
            "/spec/backends/0/health/active/timeout_ms",
            "timeout_ms must not exceed interval_ms",
        ),
        (
            json!({ "active": { "interval_ms": 1000, "timeout_ms": 1001 } }),
            "/spec/backends/0/health/active/timeout_ms",
            "timeout_ms must not exceed interval_ms",
        ),
        (
            json!({ "active": { "expected_status": { "max": 199 } } }),
            "/spec/backends/0/health/active/expected_status/min",
            "min must not exceed max",
        ),
        (
            json!({ "passive": { "ejection_ms": 300001 } }),
            "/spec/backends/0/health/passive/ejection_ms",
            "ejection_ms must not exceed max_ejection_ms",
        ),
        (
            json!({ "passive": { "ejection_ms": 2000, "max_ejection_ms": 1000 } }),
            "/spec/backends/0/health/passive/ejection_ms",
            "ejection_ms must not exceed max_ejection_ms",
        ),
        (
            json!({ "active": { "host": "api.internal:0" } }),
            "/spec/backends/0/health/active/host",
            "port must be between 1 and 65535",
        ),
        (
            json!({ "active": { "host": "api.internal:65536" } }),
            "/spec/backends/0/health/active/host",
            "port must be between 1 and 65535",
        ),
    ];
    for (health, pointer, message) in cases {
        let err = compile(&with_health(health.clone())).unwrap_err();
        assert_eq!(err.problems.len(), 1, "{health}: {err}");
        let problem = &err.problems[0];
        assert_eq!(
            (
                problem.code,
                problem.pointer.as_str(),
                problem.message.as_str()
            ),
            (codes::INVALID_VALUE, pointer, message),
            "{health}"
        );
    }
    // Equal values are allowed.
    compile(&with_health(json!({
        "active": {
            "interval_ms": 1000, "timeout_ms": 1000,
            "expected_status": { "min": 204, "max": 204 }, "host": "10.0.0.1:65535"
        },
        "passive": { "ejection_ms": 1000, "max_ejection_ms": 1000 }
    })))
    .unwrap();
}

// --- E1a: listener client_ip, ip_access and cors -----------------------------

fn compile_problems(doc: &Value) -> Vec<(&'static str, String, String)> {
    compile(doc)
        .unwrap_err()
        .problems
        .into_iter()
        .map(|p| (p.code, p.pointer, p.message))
        .collect()
}

fn invalid(pointer: &str, message: &str) -> (&'static str, String, String) {
    (
        codes::INVALID_VALUE,
        pointer.to_string(),
        message.to_string(),
    )
}

#[test]
fn client_ip_defaults_are_resolved() {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["client_ip"] = json!({ "trusted_proxies": ["10.0.0.0/8"] });
    let compiled = compile(&doc).unwrap();
    let client_ip = compiled.listeners[0].client_ip.as_ref().unwrap();
    assert_eq!(client_ip.header, ForwardedHeader::XForwardedFor);
    assert_eq!(client_ip.max_hops, 1);
    assert!(client_ip.trusted.contains("10.9.8.7".parse().unwrap()));
    assert!(
        compile(&common::minimal()).unwrap().listeners[0]
            .client_ip
            .is_none()
    );
}

#[test]
fn address_entries_are_checked_after_parsing() {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["client_ip"] = json!({
        "trusted_proxies": ["10.0.0.1/8", "::ffff:10.0.0.1", "10.0.0.0/33", "0.0.0.0/0", "::/0", "999.0.0.1", "10.0.0.1:80"]
    });
    let p = "/spec/listeners/0/client_ip/trusted_proxies";
    let trust_all =
        "trusting every address would let any client choose its IP; list the proxies' ranges";
    assert_eq!(
        compile_problems(&doc),
        [
            invalid(&format!("{p}/3"), trust_all),
            invalid(&format!("{p}/4"), trust_all),
            invalid(
                &format!("{p}/0"),
                "address bits beyond the prefix length must be zero"
            ),
            invalid(&format!("{p}/1"), "write IPv4-mapped addresses as IPv4"),
            invalid(
                &format!("{p}/2"),
                "must be an IPv4 or IPv6 address or CIDR range"
            ),
            invalid(
                &format!("{p}/5"),
                "must be an IPv4 or IPv6 address or CIDR range"
            ),
            invalid(
                &format!("{p}/6"),
                "must be an IPv4 or IPv6 address or CIDR range"
            ),
        ]
    );
}

fn ip_access(id: &str, allow: &[&str], deny: &[&str]) -> Value {
    json!({ "id": id, "kind": "ip_access", "allow": allow, "deny": deny })
}

#[test]
fn ip_access_compiles_in_policy_order_and_allows_zero_ranges_and_overlaps() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([
        ip_access(
            "office",
            &["203.0.113.0/24", "203.0.113.0/25"],
            &["203.0.113.66"]
        ),
        ip_access("block", &[], &["0.0.0.0/0", "::/0"]),
    ]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["block", "office"]);
    let compiled = compile(&doc).unwrap();
    let ids: Vec<&str> = compiled.routes[0]
        .ip_access
        .iter()
        .map(|p| p.id.as_str())
        .collect();
    assert_eq!(ids, ["block", "office"]);
    let office = &compiled.routes[0].ip_access[1];
    assert!(office.allow.contains("203.0.113.200".parse().unwrap()));
    assert!(office.deny.contains("203.0.113.66".parse().unwrap()));
    assert!(compiled.routes[0].cors.is_none());

    doc["spec"]["policies"][0]["allow"] = json!(["203.0.113.1/24", "::ffff:1.2.3.4"]);
    assert_eq!(
        compile_problems(&doc),
        [
            invalid(
                "/spec/policies/0/allow/0",
                "address bits beyond the prefix length must be zero"
            ),
            invalid(
                "/spec/policies/0/allow/1",
                "write IPv4-mapped addresses as IPv4"
            ),
        ]
    );
}

#[test]
fn ip_access_admits_by_deny_then_allow() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([
        ip_access("office", &["203.0.113.0/24"], &["203.0.113.66"]),
        ip_access("open", &[], &["198.51.100.0/24"]),
        ip_access("lan", &["127.0.0.0/8"], &[]),
    ]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["office", "open", "lan"]);
    let compiled = compile(&doc).unwrap();
    let [office, open, lan] = [
        &compiled.routes[0].ip_access[0],
        &compiled.routes[0].ip_access[1],
        &compiled.routes[0].ip_access[2],
    ];
    let ip = |s: &str| Some(s.parse().unwrap());
    // Not a fallback: deny wins, then allow; an empty allow admits everyone
    // not denied.
    for (policy, client, admitted) in [
        (office, "203.0.113.7", true),
        (office, "::ffff:203.0.113.7", true),
        (office, "203.0.113.66", false),
        (office, "198.51.100.1", false),
        (open, "192.0.2.1", true),
        (open, "203.0.113.7", true),
        (open, "198.51.100.9", false),
        (open, "::ffff:198.51.100.9", false),
        (lan, "127.0.0.1", true),
        (lan, "192.0.2.1", false),
    ] {
        assert_eq!(
            policy.admits(ip(client), false),
            admitted,
            "{} {client}",
            policy.id
        );
    }
    // A fallback client is refused by every policy (allow only, deny only,
    // allow and deny), whatever its address. No client IP is refused too.
    for policy in [office, open, lan] {
        for client in [
            "203.0.113.7",
            "203.0.113.66",
            "198.51.100.9",
            "192.0.2.1",
            "127.0.0.1",
        ] {
            assert!(
                !policy.admits(ip(client), true),
                "{} fallback {client}",
                policy.id
            );
        }
        assert!(!policy.admits(None, false), "{} no client IP", policy.id);
        assert!(!policy.admits(None, true), "{} no client IP", policy.id);
    }
}

fn cors_policy(id: &str, origins: &[&str], credentials: bool) -> Value {
    json!({
        "id": id, "kind": "cors", "allow_origins": origins, "allow_methods": ["GET", "POST"],
        "allow_headers": ["content-type"], "allow_credentials": credentials
    })
}

#[test]
fn cors_compiles_onto_the_route_with_normalised_origins() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([cors_policy(
        "web",
        &["HTTPS://App.Example.com:443", "http://localhost:5173"],
        true
    )]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["web"]);
    let compiled = compile(&doc).unwrap();
    let cors = compiled.routes[0].cors.as_ref().unwrap();
    assert_eq!(cors.policy_id, "web");
    let AllowedOrigins::List(list) = &cors.origins else {
        panic!("{:?}", cors.origins)
    };
    let mut origins: Vec<&str> = list.iter().map(String::as_str).collect();
    origins.sort();
    assert_eq!(
        origins,
        ["http://localhost:5173", "https://app.example.com"]
    );
    assert_eq!(cors.allow_methods, "GET, POST");
    assert!(cors.credentials);
}

#[test]
fn cors_origin_and_wildcard_errors() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([
        cors_policy("a", &["https://a.example/", "null"], false),
        cors_policy("b", &["https://b.example", "*"], false),
        cors_policy("c", &["*"], true),
    ]);
    let origin = "must be an origin such as https://app.example.com (scheme, host, optional port, no path), or *";
    assert_eq!(
        compile_problems(&doc),
        [
            invalid("/spec/policies/0/allow_origins/0", origin),
            invalid("/spec/policies/0/allow_origins/1", origin),
            invalid(
                "/spec/policies/1/allow_origins/1",
                "* must be the only origin"
            ),
            invalid(
                "/spec/policies/2/allow_credentials",
                "credentials cannot be allowed for the * origin; list the origins"
            ),
        ]
    );
}

#[test]
fn a_route_binds_at_most_one_cors_policy() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([
        cors_policy("a", &["https://a.example"], false),
        cors_policy("b", &["*"], false)
    ]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["a", "b"]);
    assert_eq!(
        compile_problems(&doc),
        [(
            codes::CONFLICTING_POLICIES,
            "/spec/routes/0/policy_ids".to_string(),
            "a route can bind at most one CORS policy".to_string()
        )]
    );
    // One CORS policy beside other kinds is fine.
    doc["spec"]["policies"] = json!([
        cors_policy("a", &["https://a.example"], false),
        ip_access("ip", &["10.0.0.0/8"], &[])
    ]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["ip", "a"]);
    compile(&doc).unwrap();
}

// --- E1b: route filters --------------------------------------------------------

fn with_filters(filters: Value) -> Value {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["filters"] = filters;
    doc
}

const F: &str = "/spec/routes/0/filters";
const PATH_MESSAGE: &str = "must start with / and contain no ?, #, backslash, <, >, backtick, invalid percent-encoding or dot segment";
const VALUE_MESSAGE: &str =
    "header value must be visible ASCII, space or tab, without leading or trailing whitespace";
const ONCE: &str = "a name may appear in only one operation of a modifier";

#[test]
fn filters_compile_onto_the_route_and_none_means_no_filters() {
    assert!(
        compile(&common::minimal()).unwrap().routes[0]
            .filters
            .is_none()
    );
    let doc = with_filters(json!([
        { "type": "url_rewrite", "hostname": "Orders.Internal.",
          "path": { "type": "replace_prefix_match", "value": "/orders/" } },
        { "type": "request_header_modifier", "set": [{ "name": "x-a", "value": "1" }],
          "add": [{ "name": "x-b", "value": "2" }], "remove": ["x-c"] },
        { "type": "response_header_modifier", "remove": ["server"] },
        { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }],
          "add": [{ "name": "v", "value": "2" }], "remove": ["debug"] },
    ]));
    let compiled = compile(&doc).unwrap();
    let filters = compiled.routes[0].filters.as_ref().unwrap();
    let rewrite = filters.rewrite.as_ref().unwrap();
    assert_eq!(rewrite.hostname.as_deref(), Some("orders.internal"));
    assert_eq!(
        rewrite.path,
        Some(CompiledPathRewrite::Prefix("/orders".into()))
    );
    let request = filters.request_headers.as_ref().unwrap();
    assert_eq!(request.set, [("x-a".to_string(), "1".to_string())]);
    assert_eq!(request.add, [("x-b".to_string(), "2".to_string())]);
    assert_eq!(request.remove, ["x-c"]);
    assert_eq!(
        filters.response_headers.as_ref().unwrap().remove,
        ["server"]
    );
    let query = filters.query.as_ref().unwrap();
    assert_eq!(
        (query.set.len(), query.add.len(), query.remove.len()),
        (1, 1, 1)
    );

    let doc = with_filters(json!([
        { "type": "url_rewrite", "path": { "type": "replace_full_path", "value": "/health" } }
    ]));
    let rewrite = compile(&doc).unwrap().routes[0]
        .filters
        .clone()
        .unwrap()
        .rewrite
        .unwrap();
    assert_eq!(rewrite.hostname, None);
    assert_eq!(
        rewrite.path,
        Some(CompiledPathRewrite::FullPath("/health".into()))
    );
}

#[test]
fn a_filter_type_may_appear_once_per_route() {
    let doc = with_filters(json!([
        { "type": "request_header_modifier", "remove": ["x-a"] },
        { "type": "url_rewrite", "hostname": "a.internal" },
        { "type": "request_header_modifier", "remove": ["x-b"] },
        { "type": "url_rewrite", "hostname": "b.internal" },
    ]));
    let once = "each filter type may appear once per route";
    assert_eq!(
        compile_problems(&doc),
        [
            invalid(&format!("{F}/2"), once),
            invalid(&format!("{F}/3"), once)
        ]
    );
}

#[test]
fn a_name_may_appear_in_one_operation_only() {
    let doc = with_filters(json!([
        { "type": "request_header_modifier",
          "set": [{ "name": "x-a", "value": "1" }, { "name": "x-b", "value": "1" }],
          "add": [{ "name": "x-a", "value": "2" }, { "name": "x-c", "value": "2" }],
          "remove": ["x-b", "x-c", "x-d", "x-d"] },
        { "type": "response_header_modifier",
          "set": [{ "name": "x-a", "value": "1" }, { "name": "x-a", "value": "2" }] },
        { "type": "request_query_modifier",
          "add": [{ "name": "q", "value": "1" }], "remove": ["q"] },
    ]));
    assert_eq!(
        compile_problems(&doc),
        [
            invalid(&format!("{F}/0/add/0/name"), ONCE),
            invalid(&format!("{F}/0/remove/0"), ONCE),
            invalid(&format!("{F}/0/remove/1"), ONCE),
            invalid(&format!("{F}/0/remove/3"), ONCE),
            invalid(&format!("{F}/1/set/1/name"), ONCE),
            invalid(&format!("{F}/2/remove/0"), ONCE),
        ]
    );
}

#[test]
fn header_values_are_visible_ascii_without_edge_whitespace() {
    for good in [
        "",
        "a",
        "a b",
        "a\tb",
        "text/html; charset=utf-8",
        "\"quoted\"",
        "~!@#$%^&*()",
    ] {
        let doc = with_filters(json!([
            { "type": "response_header_modifier", "set": [{ "name": "x-a", "value": good }] }
        ]));
        compile(&doc).unwrap_or_else(|e| panic!("{good:?}: {e}"));
    }
    let bad = [
        "a\r\nx-injected: 1",
        "a\nb",
        "a\rb",
        "a\u{0}b",
        "a\u{1}b",
        "a\u{7f}b",
        "é",
        "a€b",
        " lead",
        "trail ",
        "tab\t",
        "\tlead",
        " ",
    ];
    for value in bad {
        for (kind, op) in [
            ("request_header_modifier", "set"),
            ("request_header_modifier", "add"),
            ("response_header_modifier", "set"),
            ("response_header_modifier", "add"),
        ] {
            let doc =
                with_filters(json!([{ "type": kind, op: [{ "name": "x-a", "value": value }] }]));
            assert_eq!(
                compile_problems(&doc),
                [invalid(&format!("{F}/0/{op}/0/value"), VALUE_MESSAGE)],
                "{kind} {op} {value:?}"
            );
        }
    }
}

#[test]
fn rewrite_path_and_hostname_rules() {
    for good in [
        "/",
        "/orders",
        "/api/v1/",
        "/a%2Fb%3f",
        "/a;b",
        "/a.b/c..d",
        "/~user/%7E",
        "/a{b}|c^d[e]",
    ] {
        let doc = with_filters(json!([
            { "type": "url_rewrite", "path": { "type": "replace_full_path", "value": good } }
        ]));
        compile(&doc).unwrap_or_else(|e| panic!("{good:?}: {e}"));
    }
    for bad in [
        "orders",
        "/a?b",
        "/a#b",
        "/a\\b",
        "/a%zz",
        "/a%2",
        "/a%",
        "/a/../b",
        "/a/./b",
        "/a/%2e%2E/b",
        "/a/..;x/b",
        "/a/..%3b/b",
        "/a<b",
        "/a>b",
        "/a`b",
        "/a b",
        "/a\nb",
        "/é",
    ] {
        let doc = with_filters(json!([
            { "type": "url_rewrite", "path": { "type": "replace_full_path", "value": bad } }
        ]));
        assert_eq!(
            compile_problems(&doc),
            [invalid(&format!("{F}/0/path/value"), PATH_MESSAGE)],
            "{bad:?}"
        );
    }
    for (host, message) in [
        (
            "a.internal:8080",
            "hostname must not include a port or be an IPv6 literal",
        ),
        ("*.internal", "wildcard hostnames are not supported"),
        (
            "bad host",
            "hostname must be DNS labels of letters, digits and hyphens",
        ),
        (
            "-a.internal",
            "hostname must be DNS labels of letters, digits and hyphens",
        ),
    ] {
        let doc = with_filters(json!([{ "type": "url_rewrite", "hostname": host }]));
        assert_eq!(
            compile_problems(&doc),
            [invalid(&format!("{F}/0/hostname"), message)],
            "{host}"
        );
    }
}

#[test]
fn replace_prefix_match_needs_every_match_to_be_a_prefix() {
    let mut doc = with_filters(json!([
        { "type": "url_rewrite", "path": { "type": "replace_prefix_match", "value": "/orders" } }
    ]));
    compile(&doc).unwrap();
    doc["spec"]["routes"][0]["matches"] = json!([
        { "path": { "type": "PathPrefix", "value": "/api" }, "methods": ["GET"] },
        { "path": { "type": "Exact", "value": "/api/health" }, "methods": ["GET"] },
    ]);
    assert_eq!(
        compile_problems(&doc),
        [invalid(
            &format!("{F}/0/path/type"),
            "replace_prefix_match needs every match of the route to be a PathPrefix match"
        )]
    );
    doc["spec"]["routes"][0]["filters"][0]["path"]["type"] = json!("replace_full_path");
    compile(&doc).unwrap();
}

#[test]
fn a_modifier_may_change_at_most_16_kib() {
    let op = |name: &str, len: usize| json!({ "name": name, "value": "v".repeat(len) });
    // 4 x (3 + 4093) bytes is exactly 16384.
    let at_limit = json!({
        "type": "request_header_modifier",
        "set": [op("x-a", 4093), op("x-b", 4093), op("x-c", 4093), op("x-d", 4093)]
    });
    compile(&with_filters(json!([at_limit]))).unwrap();
    // Names of `remove` count too: the same four operations plus one byte more.
    assert_eq!(
        compile_problems(&with_filters(json!([{
            "type": "response_header_modifier",
            "set": [op("x-a", 4093), op("x-b", 4093), op("x-c", 4093), op("x-d", 4092)],
            "remove": ["x-ee"]
        }]))),
        [invalid(
            &format!("{F}/0"),
            "header changes are too large in total"
        )]
    );
    // 16 query changes of 1147 bytes are 18352 bytes.
    let changes: Vec<Value> = (0..16)
        .map(
            |i| json!({ "name": format!("q{i:02}{}", "n".repeat(120)), "value": "v".repeat(1024) }),
        )
        .collect();
    assert_eq!(
        compile_problems(&with_filters(
            json!([{ "type": "request_query_modifier", "add": changes }])
        )),
        [invalid(
            &format!("{F}/0"),
            "query changes are too large in total"
        )]
    );
}
