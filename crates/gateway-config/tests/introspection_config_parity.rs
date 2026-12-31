//! Schema-versus-Rust parity for the `introspection` policy and the `jwt` fields `token_profile` and
//! `required_claims`.
//!
//! `contracts/config/test-vectors/introspection-config-parity-v1.json` lists documents with the verdict
//! the JSON Schema must give and the verdict `parse_config` must give. The console reads the same file
//! (`apps/web-console/src/schema/introspectionConfigParity.test.ts`). Where the two verdicts differ the
//! case says why. A refusal by `parse_config` is held to its reason (the code and the pointer of its first
//! problem). A case with `compile` is also held to the verdict of `compile_config`.

use gateway_config::{
    CompileContext, DEFAULT_INTROSPECTION_SCOPE_CLAIMS, INTROSPECTION_CACHE_TTL_SECONDS,
    INTROSPECTION_MAX_CACHE_ENTRIES, INTROSPECTION_MAX_IN_FLIGHT, INTROSPECTION_MISS_LIMIT_PER_IP,
    INTROSPECTION_NEGATIVE_CACHE_SECONDS, INTROSPECTION_TIMEOUT_MS, IntrospectionClientAuth,
    Policy, compile_config, parse_config,
};
use serde_json::Value;
use std::collections::HashSet;

fn cases_file() -> Value {
    let path = format!(
        "{}/../../contracts/config/test-vectors/introspection-config-parity-v1.json",
        env!("CARGO_MANIFEST_DIR")
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn document(file: &Value, case: &Value) -> Vec<u8> {
    let mut doc = file["base"].clone();
    for (key, value) in case["spec"].as_object().unwrap() {
        doc["spec"][key] = value.clone();
    }
    serde_json::to_vec(&doc).unwrap()
}

#[test]
fn parse_config_gives_every_case_its_verdict() {
    let file = cases_file();
    assert_eq!(file["version"], 1);
    let cases = file["cases"].as_array().unwrap();
    // The exact count: a case dropped, or a schema field added without one, is a deliberate edit.
    assert_eq!(cases.len(), 102);
    let mut seen = HashSet::new();
    let (mut accepted, mut refused) = (0, 0);
    for case in cases {
        let id = case["id"].as_str().unwrap();
        assert!(seen.insert(id), "duplicate case id {id}");
        let result = parse_config(&document(&file, case));
        match case["rust"].as_str().unwrap() {
            "accept" => {
                if let Err(e) = result {
                    panic!("{id}: expected accept, got {e:?}");
                }
                assert!(
                    case.get("rust_problem").is_none(),
                    "{id}: only a refusal names a problem"
                );
                accepted += 1;
            }
            "refuse" => {
                let problems = result.expect_err(id).problems;
                // A refusal is held to its reason: the code and the pointer of the first problem.
                let expected = case
                    .get("rust_problem")
                    .and_then(Value::as_array)
                    .unwrap_or_else(|| panic!("{id}: a refusal names its code and pointer"));
                assert_eq!(
                    (problems[0].code, problems[0].pointer.as_str()),
                    (expected[0].as_str().unwrap(), expected[1].as_str().unwrap()),
                    "{id}: the first problem is {:?}",
                    problems[0]
                );
                refused += 1;
            }
            other => panic!("{id}: unknown verdict {other}"),
        }
    }
    assert_eq!(accepted + refused, cases.len());
    assert_eq!((accepted, refused), (46, 56));
}

#[test]
fn a_case_that_names_a_compile_verdict_gets_it() {
    let file = cases_file();
    let mut checked = 0;
    for case in file["cases"].as_array().unwrap() {
        let Some(verdict) = case.get("compile").and_then(Value::as_str) else {
            continue;
        };
        let id = case["id"].as_str().unwrap();
        let native = parse_config(&document(&file, case)).unwrap_or_else(|e| panic!("{id}: {e:?}"));
        let compiled = compile_config(native, &CompileContext::standalone());
        match verdict {
            "accept" => {
                assert!(compiled.is_ok(), "{id}: {:?}", compiled.err());
                assert!(
                    case.get("compile_code").is_none() && case.get("compile_pointer").is_none(),
                    "{id}: only a compile refusal names a code and a pointer"
                );
            }
            "refuse" => {
                let code = case["compile_code"]
                    .as_str()
                    .expect("a refusal names its code");
                let pointer = case["compile_pointer"]
                    .as_str()
                    .expect("a refusal names its pointer");
                let problems = compiled.expect_err(id).problems;
                assert!(
                    problems
                        .iter()
                        .any(|p| p.code == code && p.pointer == pointer),
                    "{id}: expected {code} at {pointer}, got {problems:?}"
                );
            }
            other => panic!("{id}: unknown verdict {other}"),
        }
        checked += 1;
    }
    assert_eq!(checked, 18);
}

#[test]
fn a_case_differs_between_schema_and_rust_only_with_a_reason() {
    let file = cases_file();
    let mut differing = Vec::new();
    for case in file["cases"].as_array().unwrap() {
        let id = case["id"].as_str().unwrap();
        let differ = case["schema"] != case["rust"];
        let reason = case.get("divergence").and_then(Value::as_str).unwrap_or("");
        assert_eq!(
            differ,
            !reason.is_empty(),
            "{id}: divergence and verdicts disagree"
        );
        if differ {
            differing.push(id.to_string());
        }
    }
    // The schema is stricter exactly here (an explicit null), and nowhere is the parser stricter.
    differing.sort();
    assert_eq!(differing, ["intro_identity_null", "jwt_profile_null"]);
}

/// The branch of the schema's `policy` union for one `kind`.
fn schema_branch(kind: &str) -> Value {
    let path = format!(
        "{}/../../contracts/config/native-v1alpha1.schema.json",
        env!("CARGO_MANIFEST_DIR")
    );
    let schema: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    schema["$defs"]["policy"]["oneOf"]
        .as_array()
        .unwrap()
        .iter()
        .find(|branch| branch["properties"]["kind"]["const"] == kind)
        .unwrap_or_else(|| panic!("the schema has no `{kind}` policy"))
        .clone()
}

fn minimal_introspection() -> gateway_config::IntrospectionPolicy {
    let file = cases_file();
    let case = file["cases"]
        .as_array()
        .unwrap()
        .iter()
        .find(|case| case["id"] == "intro_minimal")
        .unwrap();
    let native = parse_config(&document(&file, case)).unwrap();
    let Policy::Introspection(policy) = native.spec.policies[0].clone() else {
        panic!("the first policy is an introspection policy");
    };
    policy
}

#[test]
fn an_introspection_policy_that_sets_nothing_optional_uses_the_documented_defaults() {
    let policy = minimal_introspection();
    assert_eq!(
        (
            policy.timeout_ms(),
            policy.cache_ttl_seconds(),
            policy.negative_cache_seconds(),
            policy.max_cache_entries(),
            policy.max_in_flight(),
            policy.miss_limit_per_ip(),
        ),
        (1500, 30, 5, 10_000, 32, 60)
    );
    assert_eq!(
        (
            INTROSPECTION_TIMEOUT_MS,
            INTROSPECTION_CACHE_TTL_SECONDS,
            INTROSPECTION_NEGATIVE_CACHE_SECONDS,
            INTROSPECTION_MAX_CACHE_ENTRIES,
            INTROSPECTION_MAX_IN_FLIGHT,
            INTROSPECTION_MISS_LIMIT_PER_IP,
        ),
        (1500, 30, 5, 10_000, 32, 60)
    );
    assert_eq!(DEFAULT_INTROSPECTION_SCOPE_CLAIMS, ["scope"]);
    assert_eq!(policy.ca_file, None);
    assert_eq!(policy.identity, None);
    assert_eq!(policy.allow_any_authenticated, None);
    assert_eq!(policy.forward_credential, None);
    assert_eq!(policy.required_claims, None);
}

#[test]
fn the_schema_documents_the_same_defaults_and_bounds_as_the_parser() {
    let branch = schema_branch("introspection");
    let properties = &branch["properties"];
    let policy = minimal_introspection();
    for (field, default, min, max) in [
        ("timeout_ms", policy.timeout_ms(), 100, 5000),
        ("cache_ttl_seconds", policy.cache_ttl_seconds(), 0, 300),
        (
            "negative_cache_seconds",
            policy.negative_cache_seconds(),
            0,
            60,
        ),
        (
            "max_cache_entries",
            policy.max_cache_entries(),
            100,
            100_000,
        ),
        ("max_in_flight", policy.max_in_flight(), 1, 256),
        ("miss_limit_per_ip", policy.miss_limit_per_ip(), 1, 1000),
    ] {
        assert_eq!(properties[field]["default"], default, "{field}: default");
        assert_eq!(properties[field]["minimum"], min, "{field}: minimum");
        assert_eq!(properties[field]["maximum"], max, "{field}: maximum");
    }
    assert_eq!(
        properties["identity"]["properties"]["scope_claims"]["default"],
        serde_json::json!(DEFAULT_INTROSPECTION_SCOPE_CLAIMS)
    );
    assert_eq!(properties["allow_any_authenticated"]["default"], false);
    assert_eq!(properties["forward_credential"]["default"], true);
    // The keys the schema allows are the fields the parser knows: nothing else is accepted.
    assert_eq!(branch["additionalProperties"], false);
    let mut keys: Vec<&str> = properties
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .collect();
    keys.sort_unstable();
    assert_eq!(
        keys,
        [
            "allow_any_authenticated",
            "audience",
            "ca_file",
            "cache_ttl_seconds",
            "client_auth",
            "endpoint",
            "forward_credential",
            "id",
            "identity",
            "issuer",
            "kind",
            "max_cache_entries",
            "max_in_flight",
            "miss_limit_per_ip",
            "negative_cache_seconds",
            "required_claims",
            "timeout_ms",
        ]
    );
    let jwt = schema_branch("jwt");
    assert_eq!(jwt["properties"]["token_profile"]["default"], "generic");
}

#[test]
fn the_client_credentials_of_an_introspection_policy_are_secret_references_and_nothing_else() {
    let policy = minimal_introspection();
    assert_eq!(
        policy.client_auth,
        IntrospectionClientAuth::ClientSecretBasic {
            client_id: "gateway".into(),
            client_secret_ref: "idp-client-secret".into(),
        }
    );
    assert_eq!(
        policy.secret_refs(),
        [("client_secret_ref", "idp-client-secret")]
    );

    let file = cases_file();
    let case = file["cases"]
        .as_array()
        .unwrap()
        .iter()
        .find(|case| case["id"] == "intro_bearer_auth")
        .unwrap();
    let native = parse_config(&document(&file, case)).unwrap();
    let Policy::Introspection(bearer) = &native.spec.policies[0] else {
        panic!("an introspection policy");
    };
    assert_eq!(bearer.secret_refs(), [("token_ref", "idp-token")]);
}
