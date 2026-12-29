//! What the subset checker accepts, rejects and reports (section 5.2 of the E5 design).

mod common;

use common::{compiled, only_problem, problems, rejected};
use gateway_schema::{NoteCode, SchemaCode, compile, limits};
use serde_json::{Value, json};

fn unsupported(keyword: &str, value: Value) {
    let schema = json!({ "type": "object", keyword: value });
    let (code, pointer, kw) = only_problem(&schema);
    assert_eq!(code, SchemaCode::UnsupportedKeyword, "{keyword}");
    assert_eq!(pointer, format!("/{keyword}"));
    assert_eq!(kw.as_deref(), Some(keyword));
}

#[test]
fn accepts_a_typical_request_schema() {
    let schema = json!({
        "type": "object",
        "required": ["name", "qty"],
        "properties": {
            "name": { "type": "string", "minLength": 1, "maxLength": 80 },
            "qty": { "type": "integer", "minimum": 1, "maximum": 100 },
            "tags": { "type": "array", "items": { "type": "string" }, "maxItems": 8 },
            "kind": { "enum": ["a", "b", null, 3, true] },
            "fixed": { "const": "v1" },
            "price": { "type": ["number", "null"], "exclusiveMinimum": 0 }
        },
        "additionalProperties": false,
        "minProperties": 1,
        "maxProperties": 10
    });
    let compiled = compiled(&schema);
    assert!(compiled.notes.is_empty());
    let stats = compiled.schema.stats();
    assert_eq!(
        stats.serialized_bytes,
        serde_json::to_vec(&schema).unwrap().len()
    );
    // root + 6 properties + the `items` schema + `additionalProperties: false`
    assert_eq!(stats.expanded_nodes, 9);
    assert_eq!(stats.depth, 3);
    assert_eq!(stats.refs, 0);
}

#[test]
fn boolean_schemas_are_allowed_below_the_root_only() {
    compiled(
        &json!({ "properties": { "a": true, "b": false }, "items": true,
                      "additionalProperties": false, "allOf": [true, { "type": "string" }] }),
    );
    let (code, pointer, _) = only_problem(&json!(true));
    assert_eq!((code, pointer.as_str()), (SchemaCode::Invalid, ""));
    let (code, _, _) = only_problem(&json!([]));
    assert_eq!(code, SchemaCode::Invalid);
}

#[test]
fn every_unsupported_assertion_is_flagged_with_its_keyword_and_pointer() {
    unsupported("not", json!({ "type": "string" }));
    unsupported("if", json!({ "type": "string" }));
    unsupported("then", json!({ "type": "string" }));
    unsupported("else", json!({ "type": "string" }));
    unsupported("dependentRequired", json!({ "a": ["b"] }));
    unsupported("dependentSchemas", json!({ "a": true }));
    unsupported("dependencies", json!({ "a": ["b"] }));
    unsupported("patternProperties", json!({ "^a": true }));
    unsupported("propertyNames", json!({ "maxLength": 3 }));
    unsupported("contains", json!({ "type": "string" }));
    unsupported("minContains", json!(1));
    unsupported("maxContains", json!(2));
    unsupported("prefixItems", json!([{ "type": "string" }]));
    unsupported("uniqueItems", json!(true));
    unsupported("multipleOf", json!(2));
    unsupported("unevaluatedProperties", json!(false));
    unsupported("unevaluatedItems", json!(false));
    unsupported("$id", json!("https://example.test/s"));
    unsupported("$anchor", json!("a"));
    unsupported("$dynamicRef", json!("#a"));
    unsupported("$dynamicAnchor", json!("a"));
    unsupported("nullable", json!(true));
    unsupported("exampleKeyword", json!(1));
}

#[test]
fn array_form_items_is_unsupported() {
    let (code, pointer, keyword) = only_problem(&json!({ "items": [{ "type": "string" }] }));
    assert_eq!(code, SchemaCode::UnsupportedKeyword);
    assert_eq!(pointer, "/items");
    assert_eq!(keyword.as_deref(), Some("items"));
}

#[test]
fn unsupported_keywords_are_found_at_any_depth_and_all_are_listed() {
    let schema = json!({
        "properties": { "a/b": { "items": { "not": true } }, "c": { "multipleOf": 3 } },
        "allOf": [{ "if": true }]
    });
    let rejected = rejected(&schema);
    assert_eq!(
        problems(&rejected),
        vec![
            (
                SchemaCode::UnsupportedKeyword,
                "/allOf/0/if".into(),
                Some("if".into())
            ),
            (
                SchemaCode::UnsupportedKeyword,
                "/properties/a~1b/items/not".into(),
                Some("not".into())
            ),
            (
                SchemaCode::UnsupportedKeyword,
                "/properties/c/multipleOf".into(),
                Some("multipleOf".into())
            ),
        ]
    );
}

#[test]
fn an_unknown_keyword_name_in_a_problem_is_cut_and_cleaned() {
    let name = format!("bad\n{}", "k".repeat(300));
    let mut map = serde_json::Map::new();
    map.insert(name, json!(1));
    let rejected = rejected(&Value::Object(map));
    let keyword = rejected.problems[0].keyword.clone().unwrap();
    assert_eq!(keyword.len(), limits::MAX_TEXT_BYTES);
    assert!(keyword.starts_with("bad?kkk"));
}

#[test]
fn ignored_annotations_are_accepted_and_counted() {
    let schema = json!({
        "title": "t", "description": "d", "$comment": "c", "deprecated": true,
        "contentMediaType": "application/json", "contentEncoding": "base64",
        "default": 1, "example": 2, "examples": [3], "x-internal": { "a": 1 },
        "uniqueItems": false, "type": "string"
    });
    let compiled = compiled(&schema);
    assert_eq!(compiled.schema.stats().ignored_annotations, 11);
    assert!(compiled.notes.is_empty());
}

#[test]
fn format_is_reported_once_per_distinct_value_per_schema() {
    let schema = json!({
        "properties": {
            "a": { "format": "date-time" },
            "b": { "format": "date-time" },
            "c": { "format": "uuid" }
        }
    });
    let compiled = compiled(&schema);
    let got: Vec<_> = compiled
        .notes
        .iter()
        .map(|n| (n.code, n.pointer.as_str(), n.keyword, n.value.as_deref()))
        .collect();
    assert_eq!(
        got,
        vec![
            (
                NoteCode::FormatNotEnforced,
                "/properties/a/format",
                "format",
                Some("date-time")
            ),
            (
                NoteCode::FormatNotEnforced,
                "/properties/c/format",
                "format",
                Some("uuid")
            ),
        ]
    );
    let (code, pointer, _) = only_problem(&json!({ "format": 3 }));
    assert_eq!((code, pointer.as_str()), (SchemaCode::Invalid, "/format"));
}

#[test]
fn discriminator_and_read_write_only_are_annotations_reported_once_per_keyword() {
    let schema = json!({
        "discriminator": { "propertyName": "kind" },
        "properties": {
            "a": { "readOnly": true }, "b": { "readOnly": true }, "c": { "writeOnly": true },
            "d": { "discriminator": { "propertyName": "x" } }
        }
    });
    let compiled = compiled(&schema);
    let got: Vec<_> = compiled
        .notes
        .iter()
        .map(|n| (n.code, n.pointer.as_str(), n.keyword))
        .collect();
    assert_eq!(
        got,
        vec![
            (
                NoteCode::AnnotationNotEnforced,
                "/discriminator",
                "discriminator"
            ),
            (
                NoteCode::AnnotationNotEnforced,
                "/properties/a/readOnly",
                "readOnly"
            ),
            (
                NoteCode::AnnotationNotEnforced,
                "/properties/c/writeOnly",
                "writeOnly"
            ),
        ]
    );
}

#[test]
fn schema_dialect_keyword_is_accepted_only_at_the_root_and_only_as_2020_12() {
    compiled(&json!({ "$schema": "https://json-schema.org/draft/2020-12/schema" }));
    let (code, pointer, _) =
        only_problem(&json!({ "$schema": "http://json-schema.org/draft-07/schema#" }));
    assert_eq!((code, pointer.as_str()), (SchemaCode::Invalid, "/$schema"));
    let (code, pointer, _) = only_problem(&json!({ "properties": { "a": {
        "$schema": "https://json-schema.org/draft/2020-12/schema" } } }));
    assert_eq!(
        (code, pointer.as_str()),
        (SchemaCode::UnsupportedKeyword, "/properties/a/$schema")
    );
}

#[test]
fn malformed_keyword_values_are_schema_invalid_with_the_keyword_pointer() {
    let cases = [
        ("type", json!(5)),
        ("type", json!("text")),
        ("type", json!([])),
        ("type", json!(["string", "string"])),
        ("type", json!(["string", 1])),
        ("enum", json!("a")),
        ("enum", json!([{ "a": 1 }])),
        ("enum", json!([[1]])),
        ("const", json!({ "a": 1 })),
        ("const", json!([1])),
        ("minLength", json!(-1)),
        ("maxLength", json!(1.5)),
        ("minItems", json!("1")),
        ("maxItems", json!(null)),
        ("minProperties", json!(true)),
        ("maxProperties", json!(-3)),
        ("minimum", json!("1")),
        ("maximum", json!(null)),
        ("exclusiveMinimum", json!(true)),
        ("exclusiveMaximum", json!(false)),
        ("required", json!("a")),
        ("required", json!([1])),
        ("required", json!(["a", "a"])),
        ("properties", json!([])),
        ("additionalProperties", json!(1)),
        ("items", json!("string")),
        ("allOf", json!({})),
        ("allOf", json!([])),
        ("anyOf", json!([1])),
        ("oneOf", json!("x")),
        ("uniqueItems", json!("yes")),
    ];
    for (keyword, value) in cases {
        let (code, pointer, _) = only_problem(&json!({ keyword: value.clone() }));
        assert_eq!(code, SchemaCode::Invalid, "{keyword}: {value}");
        assert!(
            pointer.starts_with(&format!("/{keyword}")),
            "{keyword}: {pointer}"
        );
    }
}

#[test]
fn integral_floats_are_accepted_as_counts() {
    compiled(&json!({ "minLength": 2.0, "maxItems": 3.0 }));
}

#[test]
fn a_problem_pointer_follows_the_document_keys() {
    let (code, pointer, _) =
        only_problem(&json!({ "properties": { "a/b": { "allOf": [{ "type": 7 }] } } }));
    assert_eq!(code, SchemaCode::Invalid);
    assert_eq!(pointer, "/properties/a~1b/allOf/0/type");
}

#[test]
fn numbers_in_the_schema_keep_their_value() {
    compiled(
        &json!({ "minimum": -1.5e300, "maximum": 18446744073709551615u64, "exclusiveMinimum": 0 }),
    );
}

#[test]
fn at_most_32_problems_are_kept_and_the_rest_are_counted() {
    let mut map = serde_json::Map::new();
    for i in 0..(limits::MAX_PROBLEMS + 5) {
        map.insert(format!("k{i:03}"), json!(1));
    }
    let rejected = rejected(&Value::Object(map));
    assert_eq!(rejected.problems.len(), limits::MAX_PROBLEMS);
    assert!(rejected.truncated);
}

#[test]
fn compile_is_deterministic() {
    let schema = json!({ "properties": { "b": { "type": "string" }, "a": { "type": "integer" } },
                         "required": ["b", "a"], "format": "x" });
    let one = compile(&schema).unwrap();
    let two = compile(&schema).unwrap();
    assert_eq!(one.notes, two.notes);
    assert_eq!(one.schema.stats(), two.schema.stats());
}
