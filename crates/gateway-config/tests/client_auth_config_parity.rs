//! Schema-versus-Rust parity for the client certificate configuration shapes.
//!
//! `contracts/config/test-vectors/client-auth-config-parity-v1.json` lists documents with the verdict the
//! JSON Schema must give and the verdict `parse_config` must give. The console reads the same file
//! (`apps/web-console/src/schema/clientAuthConfigParity.test.ts`). Where the two verdicts differ the case
//! says why.

use gateway_config::{CompileContext, compile_config, parse_config};
use serde_json::Value;
use std::collections::HashSet;

fn cases_file() -> Value {
    let path = format!(
        "{}/../../contracts/config/test-vectors/client-auth-config-parity-v1.json",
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
    assert!(cases.len() >= 40, "the vector lost cases");
    let mut seen = HashSet::new();
    for case in cases {
        let id = case["id"].as_str().unwrap();
        assert!(seen.insert(id), "duplicate case id {id}");
        let result = parse_config(&document(&file, case));
        match case["rust"].as_str().unwrap() {
            "accept" => {
                if let Err(e) = result {
                    panic!("{id}: expected accept, got {e:?}");
                }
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
            }
            other => panic!("{id}: unknown verdict {other}"),
        }
        if case["rust"] == "accept" {
            assert!(
                case.get("rust_problem").is_none(),
                "{id}: only a refusal names a problem"
            );
        }
    }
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
            code => {
                let problems = compiled.expect_err(id).problems;
                assert!(
                    problems.iter().any(|p| p.code == code),
                    "{id}: expected {code}, got {problems:?}"
                );
                // Where the vector gives a pointer, it is the pointer of the first problem.
                if let Some(pointer) = case.get("compile_pointer").and_then(Value::as_str) {
                    assert_eq!(
                        (problems[0].code, problems[0].pointer.as_str()),
                        (code, pointer),
                        "{id}: the first problem is {:?}",
                        problems[0]
                    );
                }
            }
        }
        checked += 1;
    }
    assert!(checked >= 8);
}

#[test]
fn every_case_that_refuses_at_compile_time_names_the_pointer() {
    let file = cases_file();
    for case in file["cases"].as_array().unwrap() {
        let id = case["id"].as_str().unwrap();
        let refuses = case
            .get("compile")
            .and_then(Value::as_str)
            .is_some_and(|v| v != "accept");
        assert_eq!(
            refuses,
            case.get("compile_pointer").is_some(),
            "{id}: a compile refusal carries a pointer, and nothing else does"
        );
    }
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

#[test]
fn the_parser_is_never_stricter_than_the_schema_except_where_it_says_why() {
    let file = cases_file();
    let mut parser_stricter: Vec<String> = file["cases"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|c| c["schema"] == "accept" && c["rust"] == "refuse")
        .map(|c| c["id"].as_str().unwrap().to_string())
        .collect();
    parser_stricter.sort();
    assert_eq!(
        parser_stricter,
        ["policy_duplicate_revocation", "policy_duplicate_row"]
    );
}
