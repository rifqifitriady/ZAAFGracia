//! Helpers shared by the integration tests of this crate.
#![allow(dead_code)]

use gateway_schema::{Compiled, Rejected, SchemaCode, compile};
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
