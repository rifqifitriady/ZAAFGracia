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
fn a_number_no_64_bit_float_can_hold_never_reaches_the_compiler() {
    // The checker reads every number as a 64-bit float and refuses one it cannot read, so that an
    // assertion is never dropped. With the number type this workspace builds, such a number does
    // not even parse. This pins that: a feature that let it through would fail here first.
    for text in [
        r#"{"const": 1e999}"#,
        r#"{"enum": [1, 1e999]}"#,
        r#"{"minimum": 1e999}"#,
        r#"{"maximum": -1e999}"#,
        r#"{"exclusiveMinimum": 1e999}"#,
    ] {
        assert!(
            serde_json::from_str::<Value>(text).is_err(),
            "{text} parsed"
        );
    }
    // the largest and the smallest finite values are read, and keep their value
    for extreme in [f64::MAX, -f64::MAX, f64::MIN_POSITIVE, 5e-324] {
        let schema = json!({ "const": extreme });
        compiled(&schema);
        compiled(&json!({ "minimum": extreme }));
    }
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

fn invalid_at(schema: &Value, pointer: &str) {
    let (code, found, keyword) = only_problem(schema);
    assert_eq!(code, SchemaCode::Invalid, "{schema}");
    assert_eq!(found, pointer, "{schema}");
    assert_eq!(keyword, None, "{schema}");
}

#[test]
fn a_minimum_above_its_maximum_is_schema_invalid_for_every_pair_of_counts() {
    for (min, max) in [
        ("minLength", "maxLength"),
        ("minItems", "maxItems"),
        ("minProperties", "maxProperties"),
    ] {
        invalid_at(&json!({ min: 5, max: 2 }), "");
        // the pointer is the one of the schema node, not of a keyword
        invalid_at(
            &json!({ "properties": { "a": { min: 5, max: 2 } } }),
            "/properties/a",
        );
        // equal bounds allow exactly one length, so they are valid; so is the order min <= max
        compiled(&json!({ min: 3, max: 3 }));
        compiled(&json!({ min: 2, max: 3 }));
        compiled(&json!({ min: 0 }));
    }
}

#[test]
fn minimum_above_maximum_is_schema_invalid() {
    invalid_at(&json!({ "minimum": 5, "maximum": 2 }), "");
    invalid_at(&json!({ "minimum": 0.5, "maximum": 0.25 }), "");
    invalid_at(
        &json!({ "items": { "minimum": 1, "maximum": -1 } }),
        "/items",
    );
    compiled(&json!({ "minimum": 2, "maximum": 2 }));
    compiled(&json!({ "minimum": 2, "maximum": 2.0 }));
    compiled(&json!({ "minimum": -3, "maximum": 3 }));
}

#[test]
fn exclusive_bounds_are_impossible_when_no_number_satisfies_both() {
    // an exclusive bound against an exclusive bound: the lower must be strictly below the upper
    invalid_at(&json!({ "exclusiveMinimum": 5, "exclusiveMaximum": 2 }), "");
    invalid_at(&json!({ "exclusiveMinimum": 2, "exclusiveMaximum": 2 }), "");
    compiled(&json!({ "exclusiveMinimum": 2, "exclusiveMaximum": 2.5 }));
    // an exclusive bound against an inclusive one: equal values leave nothing
    invalid_at(&json!({ "exclusiveMinimum": 2, "maximum": 2 }), "");
    invalid_at(&json!({ "minimum": 2, "exclusiveMaximum": 2 }), "");
    invalid_at(&json!({ "exclusiveMinimum": 3, "maximum": 2 }), "");
    invalid_at(&json!({ "minimum": 3, "exclusiveMaximum": 2 }), "");
    compiled(&json!({ "exclusiveMinimum": 2, "maximum": 3 }));
    compiled(&json!({ "minimum": 2, "exclusiveMaximum": 3 }));
    // a pair that leaves a gap, even when other bounds are present
    invalid_at(
        &json!({ "minimum": 0, "maximum": 10, "exclusiveMinimum": 10 }),
        "",
    );
    compiled(
        &json!({ "minimum": 0, "maximum": 10, "exclusiveMinimum": 0, "exclusiveMaximum": 10 }),
    );
}

#[test]
fn each_family_of_impossible_bounds_is_reported_once_per_node() {
    let schema = json!({
        "minLength": 2, "maxLength": 1,
        "minItems": 2, "maxItems": 1,
        "minProperties": 2, "maxProperties": 1,
        "minimum": 2, "maximum": 1, "exclusiveMinimum": 3
    });
    let rejected = rejected(&schema);
    assert_eq!(rejected.problems.len(), 4);
    assert!(
        rejected
            .problems
            .iter()
            .all(|p| p.code == SchemaCode::Invalid && p.pointer.is_empty())
    );
}

fn nested_formats(path_names: &[String], leaf_formats: usize) -> Value {
    let mut leaf = serde_json::Map::new();
    for i in 0..leaf_formats {
        leaf.insert(
            format!("p{i:03}"),
            json!({ "format": format!("fmt-{i:03}") }),
        );
    }
    let mut schema = json!({ "properties": leaf });
    for name in path_names.iter().rev() {
        schema = json!({ "properties": { name.as_str(): schema } });
    }
    schema
}

#[test]
fn notes_are_capped_like_problems_and_the_rest_are_counted() {
    let at_cap = compiled(&nested_formats(&[], limits::MAX_PROBLEMS));
    assert_eq!(at_cap.notes.len(), limits::MAX_PROBLEMS);
    assert_eq!(at_cap.dropped_notes, 0);

    let over = compiled(&nested_formats(&[], limits::MAX_PROBLEMS + 9));
    assert_eq!(over.notes.len(), limits::MAX_PROBLEMS);
    assert_eq!(over.dropped_notes, 9);
    assert!(
        over.notes
            .iter()
            .all(|n| n.code == NoteCode::FormatNotEnforced)
    );

    // a rejected schema keeps and counts its notes the same way
    let mut schema = nested_formats(&[], limits::MAX_PROBLEMS + 2);
    schema["not"] = json!(true);
    let rejected = rejected(&schema);
    assert_eq!(rejected.problems.len(), 1);
    assert_eq!(rejected.notes.len(), limits::MAX_PROBLEMS);
    assert_eq!(rejected.dropped_notes, 2);
}

#[test]
fn a_note_pointer_is_cut_on_a_segment_boundary_at_256_bytes() {
    let names: Vec<String> = (0..9).map(|i| format!("{i}{}", "n".repeat(39))).collect();
    let schema = nested_formats(&names, 1);
    let mut full = String::new();
    for name in &names {
        full.push_str("/properties/");
        full.push_str(name);
    }
    full.push_str("/properties/p000/format");
    assert!(full.len() > limits::MAX_POINTER_BYTES);

    let notes = compiled(&schema).notes;
    assert_eq!(notes.len(), 1);
    let cut = &notes[0].pointer;
    assert!(cut.len() <= limits::MAX_POINTER_BYTES, "{}", cut.len());
    assert!(full.starts_with(cut.as_str()));
    // the next byte of the full pointer opens a segment, so no segment is split
    assert_eq!(full.as_bytes()[cut.len()], b'/');
    // and it is the longest such prefix
    let next = full[cut.len() + 1..]
        .find('/')
        .map_or(full.len(), |i| cut.len() + 1 + i);
    assert!(next > limits::MAX_POINTER_BYTES);

    // a pointer that fits is kept whole
    let short = compiled(&nested_formats(&names[..2], 1)).notes;
    assert_eq!(
        short[0].pointer,
        format!(
            "/properties/{}/properties/{}/properties/p000/format",
            names[0], names[1]
        )
    );
}

#[test]
fn a_note_pointer_that_ends_exactly_at_256_bytes_is_kept_whole() {
    // four segments of 12 + 52 bytes make 256 bytes; the leaf below them pushes the full pointer
    // over the cap, so the cut falls on the `/` that opens the fifth segment
    let names: Vec<String> = (0..4).map(|i| format!("{i}{}", "n".repeat(51))).collect();
    let notes = compiled(&nested_formats(&names, 1)).notes;
    assert_eq!(notes.len(), 1);
    assert_eq!(notes[0].pointer.len(), limits::MAX_POINTER_BYTES);
    assert!(notes[0].pointer.ends_with(names[3].as_str()));
}

#[test]
fn many_notes_under_a_very_long_path_stay_bounded() {
    // 10 levels of 2,400-byte names (24 KB of path) and 250 distinct formats below them: about
    // 30 KB of schema that used to produce 250 notes of 24 KB of pointer each
    let names: Vec<String> = (0..10)
        .map(|i| format!("{i}{}", "n".repeat(2_399)))
        .collect();
    let schema = nested_formats(&names, 250);
    assert!(serde_json::to_vec(&schema).unwrap().len() <= limits::MAX_SCHEMA_BYTES);
    let compiled = compiled(&schema);
    assert_eq!(compiled.notes.len(), limits::MAX_PROBLEMS);
    assert_eq!(compiled.dropped_notes, 250 - limits::MAX_PROBLEMS);
    let total: usize = compiled.notes.iter().map(|n| n.pointer.len()).sum();
    assert!(
        total <= limits::MAX_PROBLEMS * limits::MAX_POINTER_BYTES,
        "{total}"
    );
}
