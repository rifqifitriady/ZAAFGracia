//! Boundary tests for the compiler limits of section 5.3: each limit accepts exactly its value
//! and refuses one more, with `SCHEMA_LIMIT_EXCEEDED` and the label of the limit.

mod common;

use common::{compiled, only_problem, rejected};
use gateway_schema::{SchemaCode, limits};
use serde_json::{Value, json};

fn limit_exceeded(schema: &Value, label: &str) {
    let (code, _, keyword) = only_problem(schema);
    assert_eq!(code, SchemaCode::LimitExceeded, "{label}");
    assert_eq!(keyword.as_deref(), Some(label), "{label}");
}

fn nested_properties(levels: usize) -> Value {
    let mut schema = json!({ "type": "string" });
    for _ in 1..levels {
        schema = json!({ "properties": { "a": schema } });
    }
    schema
}

#[test]
fn enum_values_are_capped_at_64() {
    let values = |n: usize| Value::Array((0..n).map(|i| json!(i)).collect());
    compiled(&json!({ "enum": values(limits::MAX_ENUM_VALUES) }));
    limit_exceeded(
        &json!({ "enum": values(limits::MAX_ENUM_VALUES + 1) }),
        "enum",
    );
}

#[test]
fn branches_are_capped_at_16_for_each_combinator() {
    for keyword in ["allOf", "anyOf", "oneOf"] {
        let branches = |n: usize| Value::Array(vec![json!(true); n]);
        compiled(&json!({ keyword: branches(limits::MAX_BRANCHES) }));
        limit_exceeded(
            &json!({ keyword: branches(limits::MAX_BRANCHES + 1) }),
            keyword,
        );
    }
}

#[test]
fn properties_are_capped_at_256() {
    let props =
        |n: usize| Value::Object((0..n).map(|i| (format!("p{i:03}"), json!(true))).collect());
    // 1 root + 256 properties is within the 1,000-node cap
    compiled(&json!({ "properties": props(limits::MAX_PROPERTIES) }));
    limit_exceeded(
        &json!({ "properties": props(limits::MAX_PROPERTIES + 1) }),
        "properties",
    );
}

#[test]
fn required_entries_are_capped_at_128() {
    let names = |n: usize| Value::Array((0..n).map(|i| json!(format!("r{i:03}"))).collect());
    compiled(&json!({ "required": names(limits::MAX_REQUIRED) }));
    limit_exceeded(
        &json!({ "required": names(limits::MAX_REQUIRED + 1) }),
        "required",
    );
}

#[test]
fn schema_depth_is_capped_at_16() {
    let ok = compiled(&nested_properties(limits::MAX_SCHEMA_DEPTH));
    assert_eq!(ok.schema.stats().depth, limits::MAX_SCHEMA_DEPTH);
    limit_exceeded(&nested_properties(limits::MAX_SCHEMA_DEPTH + 1), "depth");
}

#[test]
fn serialized_size_is_capped_at_32_kib() {
    // `{"x-pad":"<n a's>"}` is n + 12 bytes
    let pad = |total: usize| json!({ "x-pad": "a".repeat(total - 12) });
    let at_cap = pad(limits::MAX_SCHEMA_BYTES);
    assert_eq!(
        serde_json::to_vec(&at_cap).unwrap().len(),
        limits::MAX_SCHEMA_BYTES
    );
    assert_eq!(
        compiled(&at_cap).schema.stats().serialized_bytes,
        limits::MAX_SCHEMA_BYTES
    );
    limit_exceeded(&pad(limits::MAX_SCHEMA_BYTES + 1), "size");
}

/// A schema whose `default` annotation is nested so that the whole document is exactly `levels`
/// levels of arrays and objects deep (the root object is level 1). The checker never walks an
/// annotation, but the source-depth guard still counts it.
fn document_with_json_depth(levels: usize) -> Value {
    assert!(levels >= 2);
    let mut deep = json!(1);
    for _ in 0..(levels - 1) {
        deep = json!([deep]);
    }
    json!({ "default": deep })
}

#[test]
fn json_nesting_of_the_document_is_guarded_before_any_walk() {
    // the root is level 1: a document of exactly MAX levels is accepted, one more is refused
    compiled(&document_with_json_depth(limits::MAX_SOURCE_JSON_DEPTH - 1));
    compiled(&document_with_json_depth(limits::MAX_SOURCE_JSON_DEPTH));
    limit_exceeded(
        &document_with_json_depth(limits::MAX_SOURCE_JSON_DEPTH + 1),
        "json_depth",
    );
}

/// A schema with exactly `n` nodes after expansion, at most 4 levels deep, built from `allOf`
/// groups of at most 16 branches.
fn schema_with_nodes(n: usize) -> Value {
    fn build(n: usize) -> Value {
        assert!(n >= 1);
        if n == 1 {
            return json!({});
        }
        let mut remaining = n - 1;
        let mut branches = Vec::new();
        let mut slots = 16usize.min(remaining);
        while remaining > 0 {
            let take = remaining.div_ceil(slots);
            branches.push(build(take));
            remaining -= take;
            slots -= 1;
        }
        json!({ "allOf": branches })
    }
    build(n)
}

#[test]
fn expanded_nodes_are_capped_at_1000() {
    for n in [1, 17, 273, 1_000] {
        let schema = schema_with_nodes(n);
        assert_eq!(compiled(&schema).schema.stats().expanded_nodes, n);
    }
    limit_exceeded(&schema_with_nodes(limits::MAX_EXPANDED_NODES + 1), "nodes");
}

#[test]
fn a_rejected_schema_still_reports_every_problem_it_found() {
    let schema = json!({ "enum": vec![json!(1); 65], "allOf": vec![json!(true); 17], "not": true });
    let rejected = rejected(&schema);
    assert_eq!(rejected.problems.len(), 3);
}
