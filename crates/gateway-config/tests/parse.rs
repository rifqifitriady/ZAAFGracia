mod common;

use gateway_config::{ConfigError, Policy, codes, parse_config};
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
    doc["spec"]["policies"] = json!([{ "id": "p", "kind": "cors" }]);
    let (code, pointer, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/policies/0/kind");
    assert!(!message.contains("cors"), "{message}");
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
