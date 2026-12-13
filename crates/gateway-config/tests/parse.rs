mod common;

use gateway_config::{ConfigError, Policy, codes, parse_config};
use serde_json::json;

fn only_problem(err: ConfigError) -> (String, String, String) {
    assert_eq!(err.problems.len(), 1, "expected one problem, got {err:?}");
    let p = &err.problems[0];
    (p.code.to_string(), p.pointer.clone(), p.message.clone())
}

#[test]
fn all_shipped_examples_parse() {
    for name in ["gateway.json", "gateway-jwt.json", "gateway-lua.json"] {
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
