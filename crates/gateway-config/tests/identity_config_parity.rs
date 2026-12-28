//! Schema-versus-Rust parity for the E2b1 configuration shapes.
//!
//! `contracts/config/test-vectors/identity-config-parity-v1.json` lists documents with the verdict the
//! JSON Schema must give and the verdict `parse_config` must give. The console reads the same file
//! (`apps/web-console/src/schema/identityConfigParity.test.ts`). Where the two verdicts differ the case
//! says why.

use gateway_config::parse_config;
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
    assert!(cases.len() >= 50, "only {} cases", cases.len());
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
    assert!(
        accepted >= 10 && refused >= 30,
        "{accepted} accepted, {refused} refused"
    );
}

#[test]
fn a_case_differs_between_schema_and_rust_only_with_a_reason() {
    let file = cases_file();
    for case in file["cases"].as_array().unwrap() {
        let id = case["id"].as_str().unwrap();
        let differ = case["schema"] != case["rust"];
        let reason = case.get("divergence").and_then(Value::as_str).unwrap_or("");
        assert_eq!(
            differ,
            !reason.is_empty(),
            "{id}: divergence and verdicts disagree"
        );
    }
}
