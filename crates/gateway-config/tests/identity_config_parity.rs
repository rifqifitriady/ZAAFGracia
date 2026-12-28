//! Schema-versus-Rust parity for the E2b1 configuration shapes.
//!
//! `contracts/config/test-vectors/identity-config-parity-v1.json` lists documents with the verdict the
//! JSON Schema must give and the verdict `parse_config` must give. The console reads the same file
//! (`apps/web-console/src/schema/identityConfigParity.test.ts`). Where the two verdicts differ the case
//! says why.

use gateway_config::{CompileContext, compile_config, parse_config};
use serde_json::Value;
use std::collections::HashSet;

fn cases_file() -> Value {
    let path = format!(
        "{}/../../contracts/config/test-vectors/identity-config-parity-v1.json",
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
    assert_eq!(cases.len(), 94);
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
                accepted += 1;
            }
            "refuse" => {
                assert!(result.is_err(), "{id}: expected refuse, but it parsed");
                refused += 1;
            }
            other => panic!("{id}: unknown verdict {other}"),
        }
    }
    assert_eq!(accepted + refused, cases.len());
    assert_eq!((accepted, refused), (49, 45));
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
            "accept" => assert!(compiled.is_ok(), "{id}: {:?}", compiled.err()),
            "refuse" => {
                let problems = compiled.expect_err(id).problems;
                assert!(
                    problems.iter().any(|p| p.code == "MISSING_DEPENDENCY"),
                    "{id}: {problems:?}"
                );
            }
            other => panic!("{id}: unknown verdict {other}"),
        }
        checked += 1;
    }
    assert_eq!(checked, 4);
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
    // The schema is stricter exactly here, and nowhere is the parser stricter than the schema.
    differing.sort();
    assert_eq!(differing, EXPECTED_DIVERGENCES);
}

const EXPECTED_DIVERGENCES: [&str; 19] = [
    "authz_consumer_64_characters",
    "authz_consumer_64_characters_require",
    "authz_consumer_leading_hyphen",
    "authz_consumer_leading_hyphen_require",
    "authz_consumer_underscore",
    "authz_consumer_underscore_require",
    "authz_consumer_unknown_method",
    "authz_consumer_unknown_method_require",
    "authz_consumer_uppercase_slug",
    "authz_consumer_uppercase_slug_require",
    "authz_consumer_uppercase_uuid",
    "authz_consumer_uppercase_uuid_require",
    "authz_consumer_without_method",
    "authz_consumer_without_method_require",
    "authz_tenant_leading_digit",
    "authz_tenant_leading_digit_deny",
    "authz_tenant_not_slug",
    "authz_tenant_not_slug_deny",
    "jwt_identity_null",
];
