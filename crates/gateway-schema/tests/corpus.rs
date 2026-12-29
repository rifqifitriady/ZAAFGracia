//! The conformance corpus: schema, instance, expected result, keyword and pointer.
//!
//! `tests/corpus/cases/*.json` is our own corpus. Each file is an array of groups:
//!
//! ```json
//! { "description": "...", "schema": { ... },
//!   "tests": [ { "description": "...", "instance": ..., "expect": "valid" },
//!              { "description": "...", "instance": ..., "expect": { "keyword": "type", "pointer": "/a" } } ] }
//! ```
//!
//! The same files feed the differential test against the reference library
//! (`tests/differential.rs`). Every group must compile; every expectation must hold exactly.

mod corpus_support;

use corpus_support::{Expect, load_groups};
use gateway_schema::{Keyword, ValidateLimits, Verdict, compile};

/// The corpus must not shrink by accident. Raise it when cases are added.
const MIN_CASES: usize = 120;

#[test]
fn every_case_of_the_corpus_holds() {
    let groups = load_groups("cases");
    let mut cases = 0;
    for group in &groups {
        let compiled = compile(&group.schema).unwrap_or_else(|rejected| {
            panic!(
                "{}: schema rejected: {:?}",
                group.description, rejected.problems
            )
        });
        for case in &group.tests {
            cases += 1;
            let validation = compiled
                .schema
                .validate(&case.instance, &ValidateLimits::default());
            let got = match validation.verdict {
                Verdict::Valid => Expect::Valid,
                Verdict::Violation(v) => Expect::Violation {
                    keyword: v.keyword.as_str().to_string(),
                    pointer: v.pointer,
                },
                Verdict::Budget(b) => {
                    panic!("{} / {}: budget {b:?}", group.description, case.description)
                }
                Verdict::Internal => panic!(
                    "{} / {}: internal error",
                    group.description, case.description
                ),
            };
            assert_eq!(
                got, case.expect,
                "{} / {}\nschema: {}\ninstance: {}",
                group.description, case.description, group.schema, case.instance
            );
        }
    }
    assert!(cases >= MIN_CASES, "only {cases} cases");
}

#[test]
fn the_corpus_expects_every_keyword_at_least_once() {
    let groups = load_groups("cases");
    let mut seen = std::collections::BTreeSet::new();
    for group in &groups {
        for case in &group.tests {
            if let Expect::Violation { keyword, .. } = &case.expect {
                seen.insert(keyword.clone());
            }
        }
    }
    for keyword in Keyword::ALL {
        if keyword == Keyword::Pattern {
            continue; // the pattern task adds its own corpus file
        }
        assert!(
            seen.contains(keyword.as_str()),
            "no case expects {keyword:?}"
        );
    }
}

#[test]
fn the_corpus_uses_every_supported_keyword_in_some_schema() {
    fn collect(value: &serde_json::Value, out: &mut std::collections::BTreeSet<String>) {
        match value {
            serde_json::Value::Object(map) => {
                for (key, inner) in map {
                    out.insert(key.clone());
                    collect(inner, out);
                }
            }
            serde_json::Value::Array(items) => items.iter().for_each(|v| collect(v, out)),
            _ => {}
        }
    }
    let mut used = std::collections::BTreeSet::new();
    for group in load_groups("cases") {
        collect(&group.schema, &mut used);
    }
    for keyword in [
        "type",
        "enum",
        "const",
        "required",
        "properties",
        "additionalProperties",
        "items",
        "minItems",
        "maxItems",
        "minProperties",
        "maxProperties",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "allOf",
        "anyOf",
        "oneOf",
        "$defs",
        "$ref",
    ] {
        assert!(used.contains(keyword), "no corpus schema uses {keyword}");
    }
}
