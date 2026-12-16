mod common;

use gateway_config::{ConfigError, FailureMode, LuaKind, Plugin, Policy, codes, parse_config};
use serde_json::{Value, json};

fn only_problem(err: ConfigError) -> (String, String, String) {
    assert_eq!(err.problems.len(), 1, "expected one problem, got {err:?}");
    let p = &err.problems[0];
    (p.code.to_string(), p.pointer.clone(), p.message.clone())
}

#[test]
fn all_shipped_examples_parse() {
    for name in [
        "gateway.json",
        "gateway-jwt.json",
        "gateway-lua.json",
        "gateway-health.json",
        "gateway-edge.json",
        "gateway-python.json",
    ] {
        let path = format!(
            "{}/../../examples/standalone/{name}",
            env!("CARGO_MANIFEST_DIR")
        );
        let bytes = std::fs::read(&path).unwrap();
        parse_config(&bytes).unwrap_or_else(|e| panic!("{name}: {e}"));
    }
}

#[test]
fn parses_policies_by_kind() {
    let path = format!(
        "{}/../../examples/standalone/gateway-jwt.json",
        env!("CARGO_MANIFEST_DIR")
    );
    let config = parse_config(&std::fs::read(path).unwrap()).unwrap();
    assert!(matches!(config.spec.policies[0], Policy::Jwt(_)));
    assert!(matches!(config.spec.policies[1], Policy::LocalRateLimit(_)));
}

#[test]
fn rejects_invalid_json_with_position() {
    let (code, pointer, message) = only_problem(parse_config(b"{\"apiVersion\":").unwrap_err());
    assert_eq!(code, codes::INVALID_JSON);
    assert_eq!(pointer, "");
    assert!(message.starts_with("invalid JSON at line 1"), "{message}");
}

#[test]
fn rejects_duplicate_keys_even_in_free_form_maps() {
    let doc = br#"{"apiVersion":"gateway.example.org/v1alpha1","apiVersion":"x"}"#;
    let (code, pointer, _) = only_problem(parse_config(doc).unwrap_err());
    assert_eq!(code, codes::DUPLICATE_KEY);
    assert_eq!(pointer, "/apiVersion");
}

#[test]
fn rejects_unknown_field_with_pointer_to_field() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["retries"] = json!(3);
    let (code, pointer, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::UNKNOWN_FIELD);
    assert_eq!(pointer, "/spec/routes/0/retries");
    assert_eq!(message, "unknown field `retries`");
}

#[test]
fn rejects_missing_field_with_pointer_to_field() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]
        .as_object_mut()
        .unwrap()
        .remove("tls");
    let (code, pointer, _) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::MISSING_FIELD);
    assert_eq!(pointer, "/spec/backends/0/tls");
}

#[test]
fn invalid_values_are_not_echoed() {
    let mut doc = common::minimal();
    doc["spec"]["limits"]["max_in_flight"] = json!("s3cr3t-token");
    let (code, pointer, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/limits/max_in_flight");
    assert!(!message.contains("s3cr3t"), "{message}");
}

#[test]
fn values_containing_the_expected_marker_are_not_echoed() {
    let mut doc = common::minimal();
    doc["spec"]["limits"]["max_in_flight"] = json!("a, expected LEAKED-1");
    let (code, _, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::INVALID_VALUE);
    assert!(!message.contains("LEAKED"), "{message}");
    assert!(message.contains("expected"), "{message}");

    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("bad, expected LEAKED-2");
    let (code, _, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::INVALID_VALUE);
    assert!(!message.contains("LEAKED"), "{message}");
}

#[test]
fn rejects_wrong_api_version() {
    let mut doc = common::minimal();
    doc["apiVersion"] = json!("gateway.example.org/v2");
    let (code, pointer, _) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/apiVersion");
}

#[test]
fn rejects_unknown_policy_kind() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([{ "id": "p", "kind": "waf" }]);
    let (code, pointer, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/policies/0/kind");
    assert!(!message.contains("waf"), "{message}");
    assert!(
        message.contains("ip_access") && message.contains("cors"),
        "{message}"
    );
}

fn jwt_example() -> serde_json::Value {
    let path = format!(
        "{}/../../examples/standalone/gateway-jwt.json",
        env!("CARGO_MANIFEST_DIR")
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn policy_problem(doc: &serde_json::Value) -> (String, String, String) {
    only_problem(parse_config(&common::bytes(doc)).unwrap_err())
}

#[test]
fn rejects_unknown_field_inside_policy() {
    let mut doc = jwt_example();
    doc["spec"]["policies"][1]["extra"] = json!(1);
    let (code, pointer, message) = policy_problem(&doc);
    assert_eq!(code, codes::UNKNOWN_FIELD);
    assert_eq!(pointer, "/spec/policies/1/extra");
    assert_eq!(message, "unknown field `extra`");
}

#[test]
fn policy_wrong_type_points_at_field() {
    let mut doc = jwt_example();
    doc["spec"]["policies"][1]["burst"] = json!("s3cr3t-token");
    let (code, pointer, message) = policy_problem(&doc);
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/policies/1/burst");
    assert!(!message.contains("s3cr3t"), "{message}");
}

#[test]
fn policy_invalid_enum_value_points_at_field() {
    let mut doc = jwt_example();
    doc["spec"]["policies"][1]["key"] = json!("s3cr3t-key");
    let (code, pointer, message) = policy_problem(&doc);
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/policies/1/key");
    assert!(!message.contains("s3cr3t"), "{message}");
}

#[test]
fn policy_missing_field_points_at_field() {
    let mut doc = jwt_example();
    doc["spec"]["policies"][1]
        .as_object_mut()
        .unwrap()
        .remove("burst");
    let (code, pointer, _) = policy_problem(&doc);
    assert_eq!(code, codes::MISSING_FIELD);
    assert_eq!(pointer, "/spec/policies/1/burst");
}

#[test]
fn policy_unknown_field_in_jwt_variant_points_at_field() {
    let mut doc = jwt_example();
    doc["spec"]["policies"][0]["extra"] = json!(1);
    let (code, pointer, _) = policy_problem(&doc);
    assert_eq!(code, codes::UNKNOWN_FIELD);
    assert_eq!(pointer, "/spec/policies/0/extra");
}

#[test]
fn policy_missing_kind_points_at_kind() {
    let mut doc = jwt_example();
    doc["spec"]["policies"][1]
        .as_object_mut()
        .unwrap()
        .remove("kind");
    let (code, pointer, _) = policy_problem(&doc);
    assert_eq!(code, codes::MISSING_FIELD);
    assert_eq!(pointer, "/spec/policies/1/kind");
}

#[test]
fn policy_non_string_kind_points_at_kind() {
    let mut doc = jwt_example();
    doc["spec"]["policies"][1]["kind"] = json!(7);
    let (code, pointer, _) = policy_problem(&doc);
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/policies/1/kind");
}

#[test]
fn policy_must_be_an_object() {
    let mut doc = jwt_example();
    doc["spec"]["policies"][1] = json!("s3cr3t");
    let (code, pointer, message) = policy_problem(&doc);
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/policies/1");
    assert!(!message.contains("s3cr3t"), "{message}");
}

#[test]
fn collects_all_schema_violations() {
    let mut doc = common::minimal();
    doc["metadata"]["name"] = json!("Bad_Name");
    doc["spec"]["limits"]["max_header_bytes"] = json!(10);
    doc["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("api");
    doc["spec"]["routes"][0]["matches"][0]["methods"] = json!(["GET", "GET"]);
    let err = parse_config(&common::bytes(&doc)).unwrap_err();
    let pointers: Vec<_> = err.problems.iter().map(|p| p.pointer.as_str()).collect();
    assert!(
        err.problems
            .iter()
            .all(|p| p.code == codes::SCHEMA_VIOLATION)
    );
    assert_eq!(
        pointers,
        [
            "/metadata/name",
            "/spec/limits/max_header_bytes",
            "/spec/routes/0/matches/0/path/value",
            "/spec/routes/0/matches/0/methods/1",
        ]
    );
}

#[test]
fn https_listener_requires_tls_block() {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    let err = parse_config(&common::bytes(&doc)).unwrap_err();
    assert_eq!(err.problems[0].pointer, "/spec/listeners/0/tls");
}

#[test]
fn backend_tls_requires_server_name() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["tls"] = json!({ "enabled": true });
    let err = parse_config(&common::bytes(&doc)).unwrap_err();
    assert_eq!(err.problems[0].pointer, "/spec/backends/0/tls/server_name");
}

#[test]
fn negative_numbers_are_invalid_values() {
    let mut doc = common::minimal();
    doc["spec"]["timeouts"]["connect_ms"] = json!(-1);
    let (code, pointer, _) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/timeouts/connect_ms");
}

#[test]
fn stream_idle_ms_is_optional_and_defaults_to_five_minutes() {
    let config = parse_config(&common::bytes(&common::minimal())).unwrap();
    assert_eq!(config.spec.timeouts.stream_idle_ms, None);
    assert_eq!(config.spec.timeouts.stream_idle(), 300_000);
    assert_eq!(gateway_config::DEFAULT_STREAM_IDLE_MS, 300_000);

    let mut doc = common::minimal();
    doc["spec"]["timeouts"]["stream_idle_ms"] = json!(1000);
    let config = parse_config(&common::bytes(&doc)).unwrap();
    assert_eq!(config.spec.timeouts.stream_idle(), 1000);
}

#[test]
fn stream_idle_ms_out_of_range_is_a_schema_violation() {
    for value in [999, 86_400_001] {
        let mut doc = common::minimal();
        doc["spec"]["timeouts"]["stream_idle_ms"] = json!(value);
        let (code, pointer, message) =
            only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
        assert_eq!(code, codes::SCHEMA_VIOLATION);
        assert_eq!(pointer, "/spec/timeouts/stream_idle_ms");
        assert_eq!(message, "must be between 1000 and 86400000");
    }
}

/// The minimal document with `health` on its only backend.
fn with_health(health: Value) -> Value {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["health"] = health;
    doc
}

fn health_problem(health: Value) -> (String, String, String) {
    only_problem(parse_config(&common::bytes(&with_health(health))).unwrap_err())
}

const PATH_MESSAGE: &str =
    "must start with / and contain only visible ASCII characters other than #";
const HOST_MESSAGE: &str = "must be a DNS name or IPv4 address with an optional port";

#[test]
fn health_is_optional_and_accepts_active_passive_or_both() {
    let config = parse_config(&common::bytes(&common::minimal())).unwrap();
    assert_eq!(config.spec.backends[0].health, None);
    for health in [
        json!({ "active": {} }),
        json!({ "passive": {} }),
        json!({
            "active": {
                "interval_ms": 1000, "timeout_ms": 100, "healthy_threshold": 10,
                "unhealthy_threshold": 1, "path": "/healthz?full=1",
                "expected_status": { "min": 200, "max": 299 }, "host": "10.0.0.1:8080"
            },
            "passive": {
                "consecutive_failures": 100, "ejection_ms": 1000,
                "max_ejection_ms": 3600000, "half_open_requests": 100
            },
            "max_ejected_percent": 0
        }),
    ] {
        parse_config(&common::bytes(&with_health(health.clone())))
            .unwrap_or_else(|e| panic!("{health}: {e}"));
    }
}

#[test]
fn health_without_active_or_passive_is_a_schema_violation() {
    let (code, pointer, message) = health_problem(json!({ "max_ejected_percent": 50 }));
    assert_eq!(code, codes::SCHEMA_VIOLATION);
    assert_eq!(pointer, "/spec/backends/0/health");
    assert_eq!(message, "must set active, passive or both");
}

#[test]
fn unknown_fields_and_wrong_types_in_health_point_at_the_field() {
    let (code, pointer, message) = health_problem(json!({ "passive": { "colour": 1 } }));
    assert_eq!(code, codes::UNKNOWN_FIELD);
    assert_eq!(pointer, "/spec/backends/0/health/passive/colour");
    assert_eq!(message, "unknown field `colour`");

    let (code, pointer, _) = health_problem(json!({ "active": { "interval_ms": "5s" } }));
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/backends/0/health/active/interval_ms");

    let (code, pointer, _) =
        health_problem(json!({ "active": { "expected_status": { "min": "200" } } }));
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(
        pointer,
        "/spec/backends/0/health/active/expected_status/min"
    );
}

#[test]
fn health_integers_out_of_range_are_schema_violations() {
    let cases: [(&str, &str, u64, &str); 20] = [
        (
            "active",
            "interval_ms",
            999,
            "must be between 1000 and 300000",
        ),
        (
            "active",
            "interval_ms",
            300_001,
            "must be between 1000 and 300000",
        ),
        ("active", "timeout_ms", 99, "must be between 100 and 60000"),
        (
            "active",
            "timeout_ms",
            60_001,
            "must be between 100 and 60000",
        ),
        ("active", "healthy_threshold", 0, "must be between 1 and 10"),
        (
            "active",
            "healthy_threshold",
            11,
            "must be between 1 and 10",
        ),
        (
            "active",
            "unhealthy_threshold",
            0,
            "must be between 1 and 10",
        ),
        (
            "active",
            "unhealthy_threshold",
            11,
            "must be between 1 and 10",
        ),
        (
            "passive",
            "consecutive_failures",
            0,
            "must be between 1 and 100",
        ),
        (
            "passive",
            "consecutive_failures",
            101,
            "must be between 1 and 100",
        ),
        (
            "passive",
            "ejection_ms",
            999,
            "must be between 1000 and 3600000",
        ),
        (
            "passive",
            "ejection_ms",
            3_600_001,
            "must be between 1000 and 3600000",
        ),
        (
            "passive",
            "max_ejection_ms",
            999,
            "must be between 1000 and 3600000",
        ),
        (
            "passive",
            "max_ejection_ms",
            3_600_001,
            "must be between 1000 and 3600000",
        ),
        (
            "passive",
            "half_open_requests",
            0,
            "must be between 1 and 100",
        ),
        (
            "passive",
            "half_open_requests",
            101,
            "must be between 1 and 100",
        ),
        ("expected_status", "min", 99, "must be between 100 and 599"),
        ("expected_status", "max", 600, "must be between 100 and 599"),
        (
            "top",
            "max_ejected_percent",
            101,
            "must be between 0 and 100",
        ),
        (
            "top",
            "max_ejected_percent",
            1_000,
            "must be between 0 and 100",
        ),
    ];
    for (block, field, value, expected) in cases {
        let (health, pointer) = match block {
            "top" => (
                json!({ "passive": {}, field: value }),
                format!("/spec/backends/0/health/{field}"),
            ),
            "expected_status" => (
                json!({ "active": { "expected_status": { field: value } } }),
                format!("/spec/backends/0/health/active/expected_status/{field}"),
            ),
            _ => (
                json!({ block: { field: value } }),
                format!("/spec/backends/0/health/{block}/{field}"),
            ),
        };
        let (code, got_pointer, message) = health_problem(health);
        assert_eq!(code, codes::SCHEMA_VIOLATION, "{block}.{field}={value}");
        assert_eq!(got_pointer, pointer);
        assert_eq!(message, expected, "{block}.{field}={value}");
    }
}

#[test]
fn probe_path_and_host_must_match_their_patterns() {
    let long_path = format!("/{}", "a".repeat(256));
    let long_name = "a".repeat(254);
    let cases: [(&str, &str, &str); 10] = [
        ("path", "healthz", PATH_MESSAGE),
        ("path", "/a b", PATH_MESSAGE),
        ("path", "/a#b", PATH_MESSAGE),
        ("path", "/é", PATH_MESSAGE),
        ("path", &long_path, "length must be between 1 and 256"),
        ("host", "api_internal", HOST_MESSAGE),
        ("host", "api.internal:", HOST_MESSAGE),
        ("host", "api.internal:123456", HOST_MESSAGE),
        ("host", "[::1]:80", HOST_MESSAGE),
        ("host", &long_name, HOST_MESSAGE),
    ];
    for (field, value, expected) in cases {
        let (code, pointer, message) = health_problem(json!({ "active": { field: value } }));
        assert_eq!(code, codes::SCHEMA_VIOLATION, "{field}={value}");
        assert_eq!(pointer, format!("/spec/backends/0/health/active/{field}"));
        assert_eq!(message, expected, "{field}={value}");
    }
    // `?`, `%` and other visible ASCII are fine; so is a 256-character path.
    let longest = format!("/{}", "a".repeat(255));
    for path in ["/", "/healthz?x=1&y=%20", longest.as_str()] {
        parse_config(&common::bytes(&with_health(
            json!({ "active": { "path": path } }),
        )))
        .unwrap_or_else(|e| panic!("{path}: {e}"));
    }
}

// --- E1a: listener client_ip, ip_access and cors -----------------------------

const RANGE_MESSAGE: &str = "must be an IPv4 or IPv6 address or CIDR range";

fn with_client_ip(client_ip: Value) -> Value {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["client_ip"] = client_ip;
    doc
}

fn with_policy(policy: Value) -> Value {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([policy]);
    doc
}

fn problems(doc: &Value) -> Vec<(String, String, String)> {
    parse_config(&common::bytes(doc))
        .unwrap_err()
        .problems
        .into_iter()
        .map(|p| (p.code.to_string(), p.pointer, p.message))
        .collect()
}

fn violation(pointer: &str, message: &str) -> (String, String, String) {
    (
        codes::SCHEMA_VIOLATION.to_string(),
        pointer.to_string(),
        message.to_string(),
    )
}

#[test]
fn client_ip_is_optional_and_accepts_its_fields() {
    let config = parse_config(&common::bytes(&common::minimal())).unwrap();
    assert_eq!(config.spec.listeners[0].client_ip, None);
    for client_ip in [
        json!({ "trusted_proxies": ["10.0.0.0/8"] }),
        json!({ "trusted_proxies": ["10.0.0.1", "2001:db8::/32"], "header": "forwarded", "max_hops": 10 }),
        json!({ "trusted_proxies": ["::1"], "header": "x_forwarded_for", "max_hops": 1 }),
    ] {
        parse_config(&common::bytes(&with_client_ip(client_ip.clone())))
            .unwrap_or_else(|e| panic!("{client_ip}: {e}"));
    }
}

#[test]
fn client_ip_bounds_are_schema_violations() {
    let p = "/spec/listeners/0/client_ip";
    let many: Vec<String> = (0..1001)
        .map(|i| format!("10.0.{}.{}", i / 256, i % 256))
        .collect();
    let cases = [
        (
            json!({ "trusted_proxies": [] }),
            violation(
                &format!("{p}/trusted_proxies"),
                "must contain at least 1 item(s)",
            ),
        ),
        (
            json!({ "trusted_proxies": many }),
            violation(
                &format!("{p}/trusted_proxies"),
                "must contain at most 1000 item(s)",
            ),
        ),
        (
            json!({ "trusted_proxies": ["10.0.0.0/8"], "max_hops": 0 }),
            violation(&format!("{p}/max_hops"), "must be between 1 and 10"),
        ),
        (
            json!({ "trusted_proxies": ["10.0.0.0/8"], "max_hops": 11 }),
            violation(&format!("{p}/max_hops"), "must be between 1 and 10"),
        ),
    ];
    for (client_ip, expected) in cases {
        assert_eq!(problems(&with_client_ip(client_ip)), [expected]);
    }
}

#[test]
fn client_ip_unknown_fields_and_bad_enums_point_at_the_field() {
    let (code, pointer, _) = only_problem(
        parse_config(&common::bytes(&with_client_ip(
            json!({ "trusted_proxies": ["10.0.0.0/8"], "trust": true }),
        )))
        .unwrap_err(),
    );
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (codes::UNKNOWN_FIELD, "/spec/listeners/0/client_ip/trust")
    );
    let (code, pointer, _) = only_problem(
        parse_config(&common::bytes(&with_client_ip(
            json!({ "trusted_proxies": ["10.0.0.0/8"], "header": "x-real-ip" }),
        )))
        .unwrap_err(),
    );
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (codes::INVALID_VALUE, "/spec/listeners/0/client_ip/header")
    );
}

#[test]
fn address_entries_must_have_the_cidr_shape() {
    let long = format!("{}/8", "1".repeat(48));
    for bad in [
        "",
        "1",
        "fe80::1%eth0",
        "[::1]",
        "10.0.0.0/8 ",
        "10.0.0.0/1234",
        "host.example",
        long.as_str(),
    ] {
        let doc = with_client_ip(json!({ "trusted_proxies": ["10.0.0.0/8", bad] }));
        assert_eq!(
            problems(&doc),
            [violation(
                "/spec/listeners/0/client_ip/trusted_proxies/1",
                RANGE_MESSAGE
            )],
            "{bad:?}"
        );
    }
}

#[test]
fn ip_access_needs_allow_or_deny_and_caps_each_list() {
    let p = "/spec/policies/0";
    assert_eq!(
        problems(&with_policy(json!({ "id": "a", "kind": "ip_access" }))),
        [violation(p, "must set allow, deny or both")]
    );
    assert_eq!(
        problems(&with_policy(
            json!({ "id": "a", "kind": "ip_access", "allow": [], "deny": [] })
        )),
        [violation(p, "must set allow, deny or both")]
    );
    let many: Vec<String> = (0..1001)
        .map(|i| format!("10.0.{}.{}", i / 256, i % 256))
        .collect();
    assert_eq!(
        problems(&with_policy(
            json!({ "id": "a", "kind": "ip_access", "deny": many })
        )),
        [violation(
            &format!("{p}/deny"),
            "must contain at most 1000 item(s)"
        )]
    );
    assert_eq!(
        problems(&with_policy(
            json!({ "id": "a", "kind": "ip_access", "allow": ["10.0.0.0/8", "nope"] })
        )),
        [violation(&format!("{p}/allow/1"), RANGE_MESSAGE)]
    );
    for ok in [
        json!({ "allow": ["10.0.0.0/8"] }),
        json!({ "deny": ["::1"] }),
    ] {
        let mut policy = json!({ "id": "a", "kind": "ip_access" });
        policy
            .as_object_mut()
            .unwrap()
            .extend(ok.as_object().unwrap().clone());
        let config = parse_config(&common::bytes(&with_policy(policy))).unwrap();
        assert!(matches!(config.spec.policies[0], Policy::IpAccess(_)));
    }
}

fn cors_policy() -> Value {
    json!({
        "id": "web", "kind": "cors",
        "allow_origins": ["https://app.example.com"],
        "allow_methods": ["GET", "POST"],
        "allow_headers": ["authorization"],
        "expose_headers": ["x-request-id"],
        "allow_credentials": true,
        "max_age_seconds": 600
    })
}

#[test]
fn cors_parses_with_and_without_its_optional_fields() {
    let config = parse_config(&common::bytes(&with_policy(cors_policy()))).unwrap();
    assert!(matches!(config.spec.policies[0], Policy::Cors(_)));
    let minimal =
        json!({ "id": "web", "kind": "cors", "allow_origins": ["*"], "allow_methods": ["GET"] });
    let config = parse_config(&common::bytes(&with_policy(minimal))).unwrap();
    let Policy::Cors(cors) = &config.spec.policies[0] else {
        panic!()
    };
    assert!(cors.allow_headers.is_empty() && cors.expose_headers.is_empty());
    assert!(!cors.allow_credentials);
    assert_eq!(cors.max_age_seconds, None);
}

#[test]
fn cors_bounds_are_schema_violations() {
    let p = "/spec/policies/0";
    let set = |field: &str, value: Value| {
        let mut policy = cors_policy();
        policy[field] = value;
        problems(&with_policy(policy))
    };
    let origins: Vec<String> = (0..101).map(|i| format!("https://o{i}.example")).collect();
    let names: Vec<String> = (0..65).map(|i| format!("x-h{i}")).collect();
    assert_eq!(
        set("allow_origins", json!([])),
        [violation(
            &format!("{p}/allow_origins"),
            "must contain at least 1 item(s)"
        )]
    );
    assert_eq!(
        set("allow_origins", json!(origins)),
        [violation(
            &format!("{p}/allow_origins"),
            "must contain at most 100 item(s)"
        )]
    );
    assert_eq!(
        set("allow_origins", json!([""])),
        [violation(
            &format!("{p}/allow_origins/0"),
            "length must be between 1 and 300"
        )]
    );
    assert_eq!(
        set("allow_methods", json!([])),
        [violation(
            &format!("{p}/allow_methods"),
            "must contain at least 1 item(s)"
        )]
    );
    assert_eq!(
        set("allow_methods", json!(["GET", "GET"])),
        [violation(
            &format!("{p}/allow_methods/1"),
            "items must be unique"
        )]
    );
    assert_eq!(
        set("allow_headers", json!(names)),
        [violation(
            &format!("{p}/allow_headers"),
            "must contain at most 64 item(s)"
        )]
    );
    assert_eq!(
        set("allow_headers", json!(["Authorization"])),
        [violation(
            &format!("{p}/allow_headers/0"),
            "must be a lowercase HTTP header name"
        )]
    );
    assert_eq!(
        set("expose_headers", json!(["*"])),
        [violation(
            &format!("{p}/expose_headers/0"),
            "* is not supported; list the header names"
        )]
    );
    assert_eq!(
        set("allow_headers", json!(["*"])),
        [violation(
            &format!("{p}/allow_headers/0"),
            "* is not supported; list the header names"
        )]
    );
    assert_eq!(
        set("expose_headers", json!(["x-a", "x-a"])),
        [violation(
            &format!("{p}/expose_headers/1"),
            "items must be unique"
        )]
    );
    assert_eq!(
        set("max_age_seconds", json!(86_401)),
        [violation(
            &format!("{p}/max_age_seconds"),
            "must be between 0 and 86400"
        )]
    );
    let (code, pointer, _) = only_problem(
        parse_config(&common::bytes(&with_policy({
            let mut policy = cors_policy();
            policy["allow_methods"] = json!(["get"]);
            policy
        })))
        .unwrap_err(),
    );
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (codes::INVALID_VALUE, "/spec/policies/0/allow_methods/0")
    );
}

// --- C4a: plugin_servers and the Python plugin form --------------------------

fn python_entry() -> Value {
    json!({
        "id": "tier-enrich",
        "kind": "python",
        "server": "enrich",
        "plugin": "tier",
        "config": { "default_tier": "free" },
        "input_headers": ["x-api-key-id"],
        "owned_headers": ["x-tier"],
        "deadline_ms": 20,
        "failure_mode": "open",
        "allow_reject": false
    })
}

fn plugin_server() -> Value {
    json!({ "id": "enrich", "socket_path": "/run/gateway-plugin/enrich.sock" })
}

fn python_doc() -> Value {
    let mut doc = common::minimal();
    doc["spec"]["plugins"] = json!([python_entry()]);
    doc["spec"]["plugin_servers"] = json!([plugin_server()]);
    doc
}

fn with_entry(entry: Value) -> Value {
    let mut doc = python_doc();
    doc["spec"]["plugins"] = json!([entry]);
    doc
}

fn with_server(server: Value) -> Value {
    let mut doc = python_doc();
    doc["spec"]["plugin_servers"] = json!([server]);
    doc
}

fn with_entry_field(field: &str, value: Value) -> Value {
    let mut entry = python_entry();
    entry[field] = value;
    with_entry(entry)
}

fn with_server_field(field: &str, value: Value) -> Value {
    let mut server = plugin_server();
    server[field] = value;
    with_server(server)
}

#[test]
fn a_python_plugin_and_its_server_parse_with_every_field() {
    let mut doc = python_doc();
    doc["spec"]["plugin_servers"] = json!([{
        "id": "enrich",
        "socket_path": "/run/gateway-plugin/enrich.sock",
        "max_in_flight": 64,
        "queue_capacity": 128,
        "queue_timeout_ms": 5,
        "max_request_bytes": 32768,
        "max_response_bytes": 16384,
        "connect_timeout_ms": 200,
        "circuit": { "failure_threshold": 5, "open_ms": 10000 },
        "peer_uid": 996
    }]);
    let config = parse_config(&common::bytes(&doc)).unwrap();
    let python = config.spec.plugins[0].as_python().unwrap();
    assert_eq!(config.spec.plugins[0].id(), "tier-enrich");
    assert!(config.spec.plugins[0].as_lua().is_none());
    assert_eq!(python.server, "enrich");
    assert_eq!(python.plugin, "tier");
    assert_eq!(python.config["default_tier"], "free");
    assert_eq!(python.input_headers, ["x-api-key-id"]);
    assert_eq!(python.owned_headers, ["x-tier"]);
    assert_eq!(python.deadline_ms, Some(20));
    assert_eq!(python.failure_mode, Some(FailureMode::Open));
    assert_eq!(python.allow_reject, Some(false));
    let server = &config.spec.plugin_servers[0];
    assert_eq!(server.socket_path, "/run/gateway-plugin/enrich.sock");
    assert_eq!(server.max_in_flight, Some(64));
    assert_eq!(server.circuit.as_ref().unwrap().open_ms, Some(10000));
    assert_eq!(server.peer_uid, Some(996));
}

#[test]
fn only_id_server_plugin_config_and_owned_headers_are_required() {
    let mut doc = common::minimal();
    doc["spec"]["plugins"] = json!([{
        "id": "stamp", "kind": "python", "server": "enrich", "plugin": "stamp",
        "config": {}, "owned_headers": ["x-stamp"]
    }]);
    doc["spec"]["plugin_servers"] = json!([plugin_server()]);
    let config = parse_config(&common::bytes(&doc)).unwrap();
    let python = config.spec.plugins[0].as_python().unwrap();
    assert!(python.input_headers.is_empty());
    assert_eq!(python.deadline_ms, None);
    assert_eq!(python.failure_mode, None);
    assert_eq!(python.allow_reject, None);
    assert_eq!(config.spec.plugin_servers[0].max_in_flight, None);
    assert_eq!(config.spec.plugin_servers[0].circuit, None);
    // What was not written is not written back (the console never adds defaults).
    let written = serde_json::to_value(&config).unwrap();
    assert!(written["spec"]["plugins"][0].get("deadline_ms").is_none());
    assert!(written["spec"]["plugins"][0].get("input_headers").is_none());
    assert!(
        written["spec"]["plugin_servers"][0]
            .get("circuit")
            .is_none()
    );
}

#[test]
fn a_python_document_round_trips_through_the_model() {
    let doc = python_doc();
    let config = parse_config(&common::bytes(&doc)).unwrap();
    assert_eq!(serde_json::to_value(&config).unwrap(), doc);
}

#[test]
fn lua_entries_with_and_without_kind_keep_working() {
    let mut doc = common::minimal();
    doc["spec"]["plugins"] = json!([
        { "id": "a", "bundle": "add-header", "config": {} },
        { "id": "b", "kind": "lua", "bundle": "add-header", "config": {} }
    ]);
    doc["spec"]["plugin_root"] = json!("/etc/gateway/plugins");
    doc["spec"]["lua_executor"] =
        json!({ "threads": 1, "queue_capacity": 8, "queue_timeout_ms": 5 });
    let config = parse_config(&common::bytes(&doc)).unwrap();
    let Plugin::Lua(a) = &config.spec.plugins[0] else {
        panic!("a is not Lua")
    };
    let Plugin::Lua(b) = &config.spec.plugins[1] else {
        panic!("b is not Lua")
    };
    assert_eq!((a.kind, b.kind), (None, Some(LuaKind::Lua)));
    assert_eq!(a.bundle, "add-header");
    // `kind` is written back exactly when the document had it.
    assert_eq!(serde_json::to_value(&config).unwrap(), doc);
    assert!(config.spec.plugin_servers.is_empty());
    assert!(
        serde_json::to_value(&config).unwrap()["spec"]
            .get("plugin_servers")
            .is_none()
    );
}

#[test]
fn an_unknown_plugin_kind_is_refused_at_kind_without_echoing_it() {
    let (code, pointer, message) = only_problem(
        parse_config(&common::bytes(&with_entry_field("kind", json!("ruby")))).unwrap_err(),
    );
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (codes::INVALID_VALUE, "/spec/plugins/0/kind")
    );
    assert!(!message.contains("ruby"), "{message}");
    assert!(
        message.contains("lua") && message.contains("python"),
        "{message}"
    );
    let (code, pointer, _) = only_problem(
        parse_config(&common::bytes(&with_entry_field("kind", json!(7)))).unwrap_err(),
    );
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (codes::INVALID_VALUE, "/spec/plugins/0/kind")
    );
}

#[test]
fn lua_and_python_fields_do_not_mix() {
    let mut lua_with_server = json!({ "id": "a", "bundle": "add-header", "config": {} });
    lua_with_server["server"] = json!("enrich");
    let (code, pointer, _) =
        only_problem(parse_config(&common::bytes(&with_entry(lua_with_server))).unwrap_err());
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (codes::UNKNOWN_FIELD, "/spec/plugins/0/server")
    );

    let (code, pointer, _) = only_problem(
        parse_config(&common::bytes(&with_entry_field(
            "bundle",
            json!("add-header"),
        )))
        .unwrap_err(),
    );
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (codes::UNKNOWN_FIELD, "/spec/plugins/0/bundle")
    );

    let mut lua_kind_python_fields =
        json!({ "id": "a", "kind": "lua", "bundle": "add-header", "config": {} });
    lua_kind_python_fields["owned_headers"] = json!(["x-a"]);
    let (code, pointer, _) = only_problem(
        parse_config(&common::bytes(&with_entry(lua_kind_python_fields))).unwrap_err(),
    );
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (codes::UNKNOWN_FIELD, "/spec/plugins/0/owned_headers")
    );
}

#[test]
fn the_required_fields_of_a_python_plugin_are_reported_by_name() {
    for field in ["id", "server", "plugin", "config", "owned_headers"] {
        let mut entry = python_entry();
        entry.as_object_mut().unwrap().remove(field);
        let (code, pointer, _) =
            only_problem(parse_config(&common::bytes(&with_entry(entry))).unwrap_err());
        assert_eq!(
            (code.as_str(), pointer.as_str()),
            (
                codes::MISSING_FIELD,
                format!("/spec/plugins/0/{field}").as_str()
            ),
            "{field}"
        );
    }
}

#[test]
fn a_plugin_that_is_not_an_object_is_refused() {
    let mut doc = python_doc();
    doc["spec"]["plugins"] = json!(["tier-enrich"]);
    let (code, pointer, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (codes::INVALID_VALUE, "/spec/plugins/0")
    );
    assert_eq!(message, "invalid value, expected a plugin object");
}

#[test]
fn plugin_server_bounds_are_schema_violations() {
    let p = "/spec/plugin_servers/0";
    let between = |field: &str, min: u64, max: u64| {
        violation(
            &format!("{p}/{field}"),
            &format!("must be between {min} and {max}"),
        )
    };
    let cases = [
        (
            with_server_field("id", json!("Enrich")),
            violation(
                &format!("{p}/id"),
                "must match ^[a-z][a-z0-9-]{0,62}$ (lowercase letter, then up to 62 lowercase letters, digits or hyphens)",
            ),
        ),
        (
            with_server_field("max_in_flight", json!(0)),
            between("max_in_flight", 1, 1024),
        ),
        (
            with_server_field("max_in_flight", json!(1025)),
            between("max_in_flight", 1, 1024),
        ),
        (
            with_server_field("queue_capacity", json!(4097)),
            between("queue_capacity", 0, 4096),
        ),
        (
            with_server_field("queue_timeout_ms", json!(0)),
            between("queue_timeout_ms", 1, 1000),
        ),
        (
            with_server_field("queue_timeout_ms", json!(1001)),
            between("queue_timeout_ms", 1, 1000),
        ),
        (
            with_server_field("max_request_bytes", json!(1023)),
            between("max_request_bytes", 1024, 1_048_576),
        ),
        (
            with_server_field("max_request_bytes", json!(1_048_577)),
            between("max_request_bytes", 1024, 1_048_576),
        ),
        (
            with_server_field("max_response_bytes", json!(255)),
            between("max_response_bytes", 256, 1_048_576),
        ),
        (
            with_server_field("connect_timeout_ms", json!(9)),
            between("connect_timeout_ms", 10, 5000),
        ),
        (
            with_server_field("connect_timeout_ms", json!(5001)),
            between("connect_timeout_ms", 10, 5000),
        ),
        (
            with_server_field("circuit", json!({ "failure_threshold": 0 })),
            between("circuit/failure_threshold", 1, 1000),
        ),
        (
            with_server_field("circuit", json!({ "failure_threshold": 1001 })),
            between("circuit/failure_threshold", 1, 1000),
        ),
        (
            with_server_field("circuit", json!({ "open_ms": 99 })),
            between("circuit/open_ms", 100, 600_000),
        ),
        (
            with_server_field("circuit", json!({ "open_ms": 600_001 })),
            between("circuit/open_ms", 100, 600_000),
        ),
        (
            with_server_field("peer_uid", json!(4_294_967_295u64)),
            between("peer_uid", 0, 4_294_967_294),
        ),
    ];
    for (doc, expected) in cases {
        assert_eq!(
            problems(&doc),
            std::slice::from_ref(&expected),
            "{expected:?}"
        );
    }
    // The extremes themselves are valid.
    for (field, value) in [
        ("max_in_flight", json!(1)),
        ("max_in_flight", json!(1024)),
        ("queue_capacity", json!(0)),
        ("queue_timeout_ms", json!(1000)),
        ("max_request_bytes", json!(1024)),
        ("max_response_bytes", json!(1_048_576)),
        ("connect_timeout_ms", json!(10)),
        (
            "circuit",
            json!({ "failure_threshold": 1000, "open_ms": 100 }),
        ),
        ("peer_uid", json!(0)),
        ("peer_uid", json!(4_294_967_294u64)),
    ] {
        parse_config(&common::bytes(&with_server_field(field, value.clone())))
            .unwrap_or_else(|e| panic!("{field} {value}: {e}"));
    }
}

#[test]
fn a_socket_path_must_be_absolute_short_and_free_of_nul() {
    let path = "/spec/plugin_servers/0/socket_path";
    let too_long = format!("/{}", "a".repeat(100));
    let wide = format!("/{}", "é".repeat(50)); // 51 characters, 101 bytes
    let cases = [
        (
            "run/gateway-plugin/enrich.sock".to_string(),
            vec![violation(path, "must be an absolute path")],
        ),
        (
            String::new(),
            vec![
                violation(path, "must be an absolute path"),
                violation(path, "length must be between 1 and 100 bytes"),
            ],
        ),
        (
            "/run/gateway\0plugin.sock".to_string(),
            vec![violation(path, "must not contain a NUL character")],
        ),
        (
            too_long,
            vec![violation(path, "length must be between 1 and 100 bytes")],
        ),
        (
            wide,
            vec![violation(path, "length must be between 1 and 100 bytes")],
        ),
    ];
    for (socket_path, expected) in cases {
        assert_eq!(
            problems(&with_server_field("socket_path", json!(socket_path))),
            expected,
            "{socket_path:?}"
        );
    }
    let exactly_100 = format!("/{}", "a".repeat(99));
    parse_config(&common::bytes(&with_server_field(
        "socket_path",
        json!(exactly_100),
    )))
    .unwrap();
}

#[test]
fn python_plugin_bounds_are_schema_violations() {
    let p = "/spec/plugins/0";
    let names = |n: usize| -> Vec<String> { (0..n).map(|i| format!("x-h{i}")).collect() };
    let cases = [
        (
            with_entry_field("server", json!("Enrich")),
            violation(
                &format!("{p}/server"),
                "must match ^[a-z][a-z0-9-]{0,62}$ (lowercase letter, then up to 62 lowercase letters, digits or hyphens)",
            ),
        ),
        (
            with_entry_field("plugin", json!("1tier")),
            violation(
                &format!("{p}/plugin"),
                "must match ^[a-z][a-z0-9-]{0,62}$ (lowercase letter, then up to 62 lowercase letters, digits or hyphens)",
            ),
        ),
        (
            with_entry_field("deadline_ms", json!(0)),
            violation(&format!("{p}/deadline_ms"), "must be between 1 and 1000"),
        ),
        (
            with_entry_field("deadline_ms", json!(1001)),
            violation(&format!("{p}/deadline_ms"), "must be between 1 and 1000"),
        ),
        (
            with_entry_field("owned_headers", json!([])),
            violation(
                &format!("{p}/owned_headers"),
                "must contain at least 1 item(s)",
            ),
        ),
        (
            with_entry_field("owned_headers", json!(names(33))),
            violation(
                &format!("{p}/owned_headers"),
                "must contain at most 32 item(s)",
            ),
        ),
        (
            with_entry_field("input_headers", json!(names(33))),
            violation(
                &format!("{p}/input_headers"),
                "must contain at most 32 item(s)",
            ),
        ),
        (
            with_entry_field("owned_headers", json!(["X-Tier"])),
            violation(
                &format!("{p}/owned_headers/0"),
                "must be a lowercase HTTP header name",
            ),
        ),
        (
            with_entry_field("input_headers", json!(["bad name"])),
            violation(
                &format!("{p}/input_headers/0"),
                "must be a lowercase HTTP header name",
            ),
        ),
        (
            with_entry_field("input_headers", json!(["*"])),
            violation(
                &format!("{p}/input_headers/0"),
                "* is not supported; list the header names",
            ),
        ),
        (
            with_entry_field("owned_headers", json!(["x-tier", "x-tier"])),
            violation(&format!("{p}/owned_headers/1"), "items must be unique"),
        ),
    ];
    for (doc, expected) in cases {
        assert_eq!(
            problems(&doc),
            std::slice::from_ref(&expected),
            "{expected:?}"
        );
    }
    parse_config(&common::bytes(&with_entry_field(
        "owned_headers",
        json!(names(32)),
    )))
    .unwrap();
    parse_config(&common::bytes(&with_entry_field(
        "deadline_ms",
        json!(1000),
    )))
    .unwrap();
}

#[test]
fn a_python_plugin_config_is_capped_at_8_kib_serialized() {
    // {"v":"..."} is 8 bytes of structure around the value.
    let fits = "a".repeat(8192 - 8);
    parse_config(&common::bytes(&with_entry_field(
        "config",
        json!({ "v": fits }),
    )))
    .unwrap();
    let over = "a".repeat(8192 - 8 + 1);
    assert_eq!(
        problems(&with_entry_field("config", json!({ "v": over }))),
        [violation(
            "/spec/plugins/0/config",
            "must be at most 8192 bytes when serialized"
        )]
    );
}

#[test]
fn plugin_server_and_circuit_unknown_fields_point_at_the_field() {
    let (code, pointer, _) = only_problem(
        parse_config(&common::bytes(&with_server_field(
            "tcp",
            json!("127.0.0.1:1"),
        )))
        .unwrap_err(),
    );
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (codes::UNKNOWN_FIELD, "/spec/plugin_servers/0/tcp")
    );
    let (code, pointer, _) = only_problem(
        parse_config(&common::bytes(&with_server_field(
            "circuit",
            json!({ "threshold": 3 }),
        )))
        .unwrap_err(),
    );
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (
            codes::UNKNOWN_FIELD,
            "/spec/plugin_servers/0/circuit/threshold"
        )
    );
    let mut doc = python_doc();
    doc["spec"]["plugin_servers"][0]
        .as_object_mut()
        .unwrap()
        .remove("socket_path");
    let (code, pointer, _) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(
        (code.as_str(), pointer.as_str()),
        (codes::MISSING_FIELD, "/spec/plugin_servers/0/socket_path")
    );
}
