//! Helpers shared by the integration tests of this crate.
#![allow(dead_code)]

use gateway_schema::{
    Compiled, Keyword, Rejected, SchemaCode, ValidateLimits, Validation, Verdict, compile,
};
use serde_json::Value;

/// Compiles and panics with the problems if the schema is rejected.
pub fn compiled(schema: &Value) -> Compiled {
    match compile(schema) {
        Ok(compiled) => compiled,
        Err(rejected) => panic!("schema rejected: {:?}", rejected.problems),
    }
}

/// Compiles and panics if the schema is accepted.
pub fn rejected(schema: &Value) -> Rejected {
    match compile(schema) {
        Ok(_) => panic!("schema accepted: {schema}"),
        Err(rejected) => rejected,
    }
}

/// The `(code, pointer, keyword)` triples of a rejection, for exact comparison.
pub fn problems(rejected: &Rejected) -> Vec<(SchemaCode, String, Option<String>)> {
    rejected
        .problems
        .iter()
        .map(|p| (p.code, p.pointer.clone(), p.keyword.clone()))
        .collect()
}

/// The single problem of a rejection.
pub fn only_problem(schema: &Value) -> (SchemaCode, String, Option<String>) {
    let rejected = rejected(schema);
    let all = problems(&rejected);
    assert_eq!(all.len(), 1, "expected one problem, got {all:?}");
    all.into_iter().next().unwrap()
}

/// Compiles `schema` and validates `instance` against it with the default budget.
pub fn check(schema: &Value, instance: &Value) -> Verdict {
    check_with(schema, instance, &ValidateLimits::default()).verdict
}

/// Compiles `schema` and validates `instance` against it under `limits`.
pub fn check_with(schema: &Value, instance: &Value, limits: &ValidateLimits) -> Validation {
    compiled(schema).schema.validate(instance, limits)
}

/// The steps one validation uses under a budget large enough never to matter.
pub fn steps(schema: &Value, instance: &Value) -> u64 {
    let limits = ValidateLimits {
        max_steps: u64::MAX / 2,
        ..ValidateLimits::default()
    };
    let validation = check_with(schema, instance, &limits);
    assert!(
        !matches!(validation.verdict, Verdict::Budget(_)),
        "{schema} <- {instance}"
    );
    validation.steps
}

/// Asserts the instance is valid.
pub fn valid(schema: &Value, instance: &Value) {
    assert_eq!(
        check(schema, instance),
        Verdict::Valid,
        "{schema} <- {instance}"
    );
}

/// Asserts the instance violates the schema and returns the keyword and the pointer.
pub fn violation(schema: &Value, instance: &Value) -> (Keyword, String) {
    match check(schema, instance) {
        Verdict::Violation(v) => (v.keyword, v.pointer),
        other => panic!("expected a violation, got {other:?}: {schema} <- {instance}"),
    }
}

/// Asserts the first violation is `keyword` at `pointer`.
pub fn invalid(schema: &Value, instance: &Value, keyword: Keyword, pointer: &str) {
    let got = violation(schema, instance);
    assert_eq!(
        got,
        (keyword, pointer.to_string()),
        "{schema} <- {instance}"
    );
}
