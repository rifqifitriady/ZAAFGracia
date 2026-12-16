//! Schema-versus-Rust parity for the plugin configuration shape (C4a).
//!
//! `contracts/config/test-vectors/plugin-config-parity-v1.json` lists documents with the verdict the
//! JSON Schema must give and the verdict `parse_config` must give. The console reads the same file
//! (`apps/web-console/src/schema/pluginConfigParity.test.ts`). Where the two verdicts differ the
//! case says why: JSON Schema cannot count bytes or measure a serialized object, and the gateway
//! reads an explicit `null` on an optional field as absent (the `*_null` cases pin it).

use gateway_config::parse_config;
use serde_json::Value;
use std::collections::HashSet;

fn cases_file() -> Value {
    let path = format!(
        "{}/../../contracts/config/test-vectors/plugin-config-parity-v1.json",
        env!("CARGO_MANIFEST_DIR")
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

/// `{"$repeat": {"prefix", "text", "times"}}` stands for `prefix + text * times`.
fn expand(value: &mut Value) {
    match value {
        Value::Array(items) => items.iter_mut().for_each(expand),
        Value::Object(map) if map.len() == 1 && map.contains_key("$repeat") => {
            let r = &map["$repeat"];
            let times = usize::try_from(r["times"].as_u64().unwrap()).unwrap();
            let text = format!(
                "{}{}",
                r["prefix"].as_str().unwrap(),
                r["text"].as_str().unwrap().repeat(times)
            );
            *value = Value::String(text);
        }
        Value::Object(map) => map.values_mut().for_each(expand),
        _ => {}
    }
}

fn document(file: &Value, case: &Value) -> Vec<u8> {
    let mut doc = file["base"].clone();
    for (key, value) in case["spec"].as_object().unwrap() {
        doc["spec"][key] = value.clone();
    }
    expand(&mut doc);
    serde_json::to_vec(&doc).unwrap()
}

#[test]
fn parse_config_gives_every_case_its_verdict() {
    let file = cases_file();
    assert_eq!(file["version"], 1);
    let cases = file["cases"].as_array().unwrap();
    assert!(cases.len() >= 118, "only {} cases", cases.len());
    let mut seen = HashSet::new();
    let (mut accepted, mut refused) = (0, 0);
    for case in cases {
        let id = case["id"].as_str().unwrap();
        assert!(seen.insert(id), "duplicate case id {id}");
        let expected = &case["rust"];
        let result = parse_config(&document(&file, case));
        match expected["verdict"].as_str().unwrap() {
            "accept" => {
                if let Err(e) = result {
                    panic!("{id}: expected accept, got {e:?}");
                }
                accepted += 1;
            }
            "refuse" => {
                let Err(err) = result else {
                    panic!("{id}: expected refuse, but the document parsed");
                };
                let found = err.problems.iter().any(|p| {
                    p.code == expected["code"].as_str().unwrap()
                        && p.pointer == expected["pointer"].as_str().unwrap()
                });
                assert!(found, "{id}: expected {expected}, got {:?}", err.problems);
                refused += 1;
            }
            other => panic!("{id}: unknown verdict {other}"),
        }
    }
    // Every case ran: the two counts add up to the file, and neither side is empty.
    assert_eq!(accepted + refused, cases.len());
    assert!(accepted >= 33, "only {accepted} accepted cases");
    assert!(refused >= 85, "only {refused} refused cases");
}

#[test]
fn a_case_differs_between_schema_and_rust_only_with_a_reason() {
    let file = cases_file();
    let mut divergent = Vec::new();
    for case in file["cases"].as_array().unwrap() {
        let id = case["id"].as_str().unwrap();
        let differ = case["schema"]["verdict"] != case["rust"]["verdict"];
        let reason = case.get("divergence").and_then(Value::as_str).unwrap_or("");
        assert_eq!(
            differ,
            !reason.is_empty(),
            "{id}: divergence and verdicts disagree"
        );
        if differ {
            divergent.push(id.to_owned());
        }
    }
    assert!(
        divergent.len() >= 13,
        "only {} divergent cases",
        divergent.len()
    );
    // The known limits of JSON Schema stay pinned by name and by side.
    let side = |id: &str| {
        let case = file["cases"]
            .as_array()
            .unwrap()
            .iter()
            .find(|c| c["id"] == id)
            .unwrap_or_else(|| panic!("case {id} is missing"));
        (
            case["schema"]["verdict"].as_str().unwrap().to_owned(),
            case["rust"]["verdict"].as_str().unwrap().to_owned(),
        )
    };
    let looser_schema = ("accept".to_owned(), "refuse".to_owned());
    let stricter_schema = ("refuse".to_owned(), "accept".to_owned());
    for id in [
        "socket_path_51_chars_101_bytes",
        "socket_path_51_chars_four_byte_emoji",
        "socket_path_100_chars_199_bytes",
        "config_8193_serialized_bytes",
    ] {
        assert_eq!(side(id), looser_schema, "{id}");
    }
    for id in ["circuit_null", "deadline_ms_null", "peer_uid_null"] {
        assert_eq!(side(id), stricter_schema, "{id}");
    }
}
