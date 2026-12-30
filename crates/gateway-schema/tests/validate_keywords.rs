//! Validation of one JSON value, keyword by keyword: what passes, which keyword is reported
//! first and where (sections 5.2 and 8.5 of the E5 design).

mod common;

use common::{invalid, valid, violation};
use gateway_schema::Keyword::*;
use serde_json::json;

#[test]
fn type_names_and_integers() {
    valid(&json!({ "type": "string" }), &json!("a"));
    valid(&json!({ "type": "number" }), &json!(1.5));
    valid(&json!({ "type": "number" }), &json!(3));
    valid(&json!({ "type": "integer" }), &json!(3));
    valid(&json!({ "type": "integer" }), &json!(3.0));
    valid(&json!({ "type": "integer" }), &json!(1e3));
    valid(&json!({ "type": "boolean" }), &json!(false));
    valid(&json!({ "type": "null" }), &json!(null));
    valid(&json!({ "type": "object" }), &json!({}));
    valid(&json!({ "type": "array" }), &json!([]));
    valid(&json!({ "type": ["string", "null"] }), &json!(null));
    valid(&json!({ "type": ["integer", "string"] }), &json!("x"));
    invalid(&json!({ "type": "integer" }), &json!(3.5), Type, "");
    invalid(&json!({ "type": "integer" }), &json!("3"), Type, "");
    invalid(&json!({ "type": "string" }), &json!(1), Type, "");
    invalid(&json!({ "type": "number" }), &json!("1"), Type, "");
    invalid(&json!({ "type": "boolean" }), &json!(0), Type, "");
    invalid(&json!({ "type": "null" }), &json!(false), Type, "");
    invalid(&json!({ "type": "object" }), &json!([]), Type, "");
    invalid(&json!({ "type": "array" }), &json!({}), Type, "");
    invalid(&json!({ "type": ["string", "null"] }), &json!(1), Type, "");
}

#[test]
fn a_schema_without_type_accepts_every_kind_of_value() {
    for value in [
        json!(null),
        json!(true),
        json!(1),
        json!("a"),
        json!([1]),
        json!({"a": 1}),
    ] {
        valid(&json!({}), &value);
    }
}

#[test]
fn enum_and_const_compare_scalars_by_kind_and_value() {
    let schema = json!({ "enum": ["a", 1, true, null] });
    for ok in [json!("a"), json!(1), json!(1.0), json!(true), json!(null)] {
        valid(&schema, &ok);
    }
    for bad in [
        json!("b"),
        json!(2),
        json!(false),
        json!(0),
        json!("1"),
        json!([]),
        json!({}),
    ] {
        invalid(&schema, &bad, Enum, "");
    }
    // `false` is not 0 and `true` is not 1
    invalid(&json!({ "enum": [0] }), &json!(false), Enum, "");
    invalid(&json!({ "enum": [1] }), &json!(true), Enum, "");
    valid(&json!({ "const": "v1" }), &json!("v1"));
    valid(&json!({ "const": null }), &json!(null));
    invalid(&json!({ "const": "v1" }), &json!("v2"), Const, "");
    invalid(&json!({ "const": 1 }), &json!(true), Const, "");
    invalid(&json!({ "const": false }), &json!(null), Const, "");
}

#[test]
fn string_bounds_count_unicode_code_points() {
    let schema = json!({ "minLength": 2, "maxLength": 3 });
    valid(&schema, &json!("ab"));
    valid(&schema, &json!("abc"));
    valid(&schema, &json!("é€"));
    // four bytes in UTF-8, one code point
    invalid(&schema, &json!("\u{1F600}"), MinLength, "");
    valid(&schema, &json!("\u{1F600}\u{1F600}"));
    invalid(&schema, &json!("a"), MinLength, "");
    invalid(&schema, &json!("abcd"), MaxLength, "");
    // bounds only apply to strings
    valid(&schema, &json!(1));
    valid(&schema, &json!(null));
}

#[test]
fn number_bounds_include_and_exclude_the_limit() {
    let schema = json!({ "minimum": 1, "maximum": 10 });
    valid(&schema, &json!(1));
    valid(&schema, &json!(10));
    valid(&schema, &json!(5.5));
    invalid(&schema, &json!(0.999), Minimum, "");
    invalid(&schema, &json!(10.001), Maximum, "");
    let schema = json!({ "exclusiveMinimum": 0, "exclusiveMaximum": 1 });
    valid(&schema, &json!(0.5));
    invalid(&schema, &json!(0), ExclusiveMinimum, "");
    invalid(&schema, &json!(1), ExclusiveMaximum, "");
    invalid(&schema, &json!(-3), ExclusiveMinimum, "");
    // bounds only apply to numbers
    valid(&schema, &json!("zzz"));
    valid(&schema, &json!(true));
}

#[test]
fn numbers_compare_as_64_bit_floats() {
    valid(
        &json!({ "maximum": 9007199254740992u64 }),
        &json!(9007199254740993u64),
    );
    valid(&json!({ "minimum": 0.1 }), &json!(0.1));
    valid(&json!({ "const": 1 }), &json!(1.0));
    valid(
        &json!({ "type": "integer", "minimum": 18446744073709551615u64 }),
        &json!(18446744073709551615u64),
    );
}

#[test]
fn extreme_numbers_in_an_instance_get_a_normal_verdict() {
    // a 400-digit integer and an exponent past the range of a 64-bit float do not parse, so a
    // body that holds one never gets as far as the validator
    let huge = format!("[{}]", "9".repeat(400));
    assert!(serde_json::from_str::<serde_json::Value>(&huge).is_err());
    assert!(serde_json::from_str::<serde_json::Value>("[1e999]").is_err());
    assert!(serde_json::from_str::<serde_json::Value>("[-1e999]").is_err());

    let bounded = json!({ "minimum": -1e300, "maximum": 1e300 });
    let numeric = json!({ "type": "number" });
    let whole = json!({ "type": "integer" });
    let parse = |text: &str| serde_json::from_str::<serde_json::Value>(text).unwrap();
    for text in [
        "1e308",
        "-1e308",
        "1.7976931348623157e308",
        "5e-324",
        "-0.0",
        "18446744073709551615",
        "-9223372036854775808",
        "1e-400",
    ] {
        let value = parse(text);
        valid(&numeric, &value);
        // a verdict, never an internal error and never a budget
        let verdict = common::check(&bounded, &value);
        assert!(
            matches!(
                verdict,
                gateway_schema::Verdict::Valid | gateway_schema::Verdict::Violation(_)
            ),
            "{text}: {verdict:?}"
        );
    }
    invalid(&bounded, &parse("1e308"), Maximum, "");
    invalid(&bounded, &parse("-1e308"), Minimum, "");
    valid(&bounded, &parse("5e-324"));
    valid(&bounded, &parse("-0.0"));
    valid(&whole, &parse("1e308"));
    valid(&whole, &parse("18446744073709551615"));
    invalid(&whole, &parse("5e-324"), Type, "");
    valid(&json!({ "const": 5e-324 }), &parse("5e-324"));
    valid(&json!({ "enum": [1e308, -1e308] }), &parse("-1e308"));
}

#[test]
fn array_and_object_bounds() {
    let schema = json!({ "minItems": 1, "maxItems": 2 });
    valid(&schema, &json!([1]));
    valid(&schema, &json!([1, 2]));
    invalid(&schema, &json!([]), MinItems, "");
    invalid(&schema, &json!([1, 2, 3]), MaxItems, "");
    valid(&schema, &json!("not an array"));
    let schema = json!({ "minProperties": 1, "maxProperties": 2 });
    valid(&schema, &json!({ "a": 1 }));
    invalid(&schema, &json!({}), MinProperties, "");
    invalid(
        &schema,
        &json!({ "a": 1, "b": 2, "c": 3 }),
        MaxProperties,
        "",
    );
    valid(&schema, &json!([1, 2, 3]));
}

#[test]
fn required_reports_the_object_and_never_the_missing_name() {
    let schema = json!({ "required": ["id", "name"] });
    valid(&schema, &json!({ "id": 1, "name": "n", "extra": true }));
    invalid(&schema, &json!({ "id": 1 }), Required, "");
    invalid(&schema, &json!({}), Required, "");
    let nested = json!({ "properties": { "item": { "required": ["sku"] } } });
    invalid(&nested, &json!({ "item": {} }), Required, "/item");
    // a non-object has nothing to require
    valid(&schema, &json!([1]));
    valid(&schema, &json!("x"));
}

#[test]
fn properties_apply_to_present_members_only() {
    let schema = json!({ "properties": { "a": { "type": "integer" }, "b": { "type": "string" } } });
    valid(&schema, &json!({}));
    valid(&schema, &json!({ "a": 1 }));
    valid(&schema, &json!({ "a": 1, "b": "x", "other": [] }));
    invalid(&schema, &json!({ "a": "no" }), Type, "/a");
    invalid(&schema, &json!({ "b": 3 }), Type, "/b");
}

#[test]
fn additional_properties_sees_only_this_schemas_own_properties() {
    let closed = json!({ "properties": { "a": true }, "additionalProperties": false });
    valid(&closed, &json!({ "a": 1 }));
    valid(&closed, &json!({}));
    invalid(
        &closed,
        &json!({ "a": 1, "z": 2 }),
        AdditionalProperties,
        "",
    );
    let typed =
        json!({ "properties": { "a": true }, "additionalProperties": { "type": "integer" } });
    valid(&typed, &json!({ "a": "x", "n": 5 }));
    invalid(&typed, &json!({ "n": "five" }), AdditionalProperties, "");
    // no merging across allOf: `b` is additional for the sibling that declares only `a`
    let combined = json!({
        "allOf": [
            { "properties": { "a": true }, "additionalProperties": false },
            { "properties": { "b": true } }
        ]
    });
    invalid(&combined, &json!({ "a": 1, "b": 2 }), AllOf, "");
    // `additionalProperties: true` and an absent keyword are the same
    valid(&json!({ "additionalProperties": true }), &json!({ "q": 1 }));
}

#[test]
fn a_violation_below_an_undeclared_property_is_reported_at_the_object() {
    let schema = json!({
        "properties": { "known": { "type": "object", "additionalProperties": {
            "type": "array", "items": { "type": "string" } } } }
    });
    // the client chose `secret_name` and the element index: neither may reach the response
    let instance = json!({ "known": { "secret_name": ["ok", 7] } });
    invalid(&schema, &instance, AdditionalProperties, "/known");
    let hidden = json!({ "additionalProperties": { "properties": { "x": { "type": "string" } } } });
    invalid(
        &hidden,
        &json!({ "client-key": { "x": 1 } }),
        AdditionalProperties,
        "",
    );
}

#[test]
fn items_apply_to_every_element_and_the_pointer_has_the_index() {
    let schema = json!({ "items": { "type": "integer" } });
    valid(&schema, &json!([]));
    valid(&schema, &json!([1, 2, 3]));
    invalid(&schema, &json!([1, 2, "3", "4"]), Type, "/2");
    let nested = json!({ "properties": { "rows": { "items": { "properties": { "n": { "minimum": 1 } } } } } });
    invalid(
        &nested,
        &json!({ "rows": [{ "n": 5 }, { "n": 0 }] }),
        Minimum,
        "/rows/1/n",
    );
    let none = json!({ "items": false });
    valid(&none, &json!([]));
    invalid(&none, &json!([1]), FalseSchema, "/0");
}

#[test]
fn boolean_schemas() {
    valid(&json!({ "properties": { "a": true } }), &json!({ "a": 1 }));
    invalid(
        &json!({ "properties": { "a": false } }),
        &json!({ "a": 1 }),
        FalseSchema,
        "/a",
    );
    valid(&json!({ "properties": { "a": false } }), &json!({}));
}

#[test]
fn all_of_requires_every_branch_and_reports_the_combinator() {
    let schema =
        json!({ "allOf": [{ "type": "object" }, { "required": ["a"] }, { "maxProperties": 1 }] });
    valid(&schema, &json!({ "a": 1 }));
    invalid(&schema, &json!([]), AllOf, "");
    invalid(&schema, &json!({ "b": 1 }), AllOf, "");
    invalid(&schema, &json!({ "a": 1, "b": 2 }), AllOf, "");
    let nested =
        json!({ "properties": { "x": { "allOf": [{ "type": "string" }, { "minLength": 3 }] } } });
    invalid(&nested, &json!({ "x": "ab" }), AllOf, "/x");
}

#[test]
fn any_of_needs_one_branch_and_reports_the_combinator() {
    let schema = json!({ "anyOf": [{ "type": "string" }, { "type": "integer", "minimum": 5 }] });
    valid(&schema, &json!("x"));
    valid(&schema, &json!(7));
    invalid(&schema, &json!(2), AnyOf, "");
    invalid(&schema, &json!(null), AnyOf, "");
    // both branches match: still fine
    valid(&json!({ "anyOf": [true, true] }), &json!(1));
}

#[test]
fn one_of_needs_exactly_one_branch() {
    let schema = json!({ "oneOf": [{ "type": "integer" }, { "type": "number", "minimum": 3 }] });
    valid(&schema, &json!(1));
    valid(&schema, &json!(3.5));
    // zero matches
    invalid(&schema, &json!("x"), OneOf, "");
    invalid(
        &json!({ "oneOf": [{ "type": "string" }, { "type": "string", "minLength": 5 }] }),
        &json!(1),
        OneOf,
        "",
    );
    // two matches
    invalid(&schema, &json!(5), OneOf, "");
    invalid(&json!({ "oneOf": [true, true] }), &json!(1), OneOf, "");
}

#[test]
fn a_combinator_never_shows_which_branch_was_closest() {
    let schema = json!({
        "anyOf": [
            { "properties": { "secret_field": { "type": "string" } }, "required": ["secret_field"] },
            { "properties": { "other": { "type": "integer" } }, "required": ["other"] }
        ]
    });
    let got = violation(&schema, &json!({ "secret_field": 5 }));
    assert_eq!(got, (AnyOf, String::new()));
}

#[test]
fn keywords_run_in_the_fixed_order_and_the_first_violation_ends_the_check() {
    // Bounds that no value can meet are refused when the schema is compiled, so one value never
    // breaks a minimum and its maximum together. The order is checked across the groups instead.
    let schema = json!({
        "type": "string", "enum": ["abc", "xyz"], "const": "xyz", "minLength": 5, "allOf": [false]
    });
    invalid(&schema, &json!(7), Type, "");
    invalid(&schema, &json!("zzz"), Enum, "");
    invalid(&schema, &json!("abc"), Const, "");
    invalid(&schema, &json!("xyz"), MinLength, "");
    invalid(
        &json!({ "type": "string", "maxLength": 2, "allOf": [false] }),
        &json!("abc"),
        MaxLength,
        "",
    );
    // the lower bounds come before the upper bounds, inclusive before exclusive
    let schema = json!({ "minimum": 1, "exclusiveMinimum": 5, "maximum": 10 });
    invalid(&schema, &json!(0), Minimum, "");
    invalid(&schema, &json!(3), ExclusiveMinimum, "");
    let schema = json!({ "maximum": 10, "exclusiveMaximum": 5, "allOf": [false] });
    invalid(&schema, &json!(20), Maximum, "");
    invalid(&schema, &json!(7), ExclusiveMaximum, "");
    invalid(&schema, &json!(1), AllOf, "");
    let schema = json!({ "minItems": 3, "required": ["a"], "items": false });
    invalid(&schema, &json!([1]), MinItems, "");
    let schema = json!({ "minProperties": 2, "required": ["a"], "properties": { "b": false } });
    invalid(&schema, &json!({ "b": 1 }), MinProperties, "");
    let schema = json!({ "required": ["a"], "properties": { "b": false } });
    invalid(&schema, &json!({ "b": 1 }), Required, "");
    let schema = json!({ "properties": { "b": false }, "additionalProperties": false });
    invalid(&schema, &json!({ "b": 1, "c": 1 }), FalseSchema, "/b");
    let schema = json!({ "additionalProperties": false, "allOf": [false] });
    invalid(&schema, &json!({ "c": 1 }), AdditionalProperties, "");
    let schema = json!({ "allOf": [false], "anyOf": [false], "oneOf": [false] });
    invalid(&schema, &json!(1), AllOf, "");
    let schema = json!({ "anyOf": [false], "oneOf": [false] });
    invalid(&schema, &json!(1), AnyOf, "");
}

#[test]
fn properties_are_visited_in_the_schemas_sorted_order_not_the_clients() {
    let schema = json!({ "properties": { "b": { "type": "string" }, "a": { "type": "string" } } });
    // `b` comes first in the instance text and in a reversed map; `a` is reported
    invalid(&schema, &json!({ "b": 1, "a": 2 }), Type, "/a");
    let text = r#"{"b": 1, "a": 2}"#;
    invalid(&schema, &serde_json::from_str(text).unwrap(), Type, "/a");
}

#[test]
fn pointers_escape_names_and_stop_at_256_bytes() {
    let schema =
        json!({ "properties": { "a/b": { "properties": { "c~d": { "type": "string" } } } } });
    invalid(&schema, &json!({ "a/b": { "c~d": 1 } }), Type, "/a~1b/c~0d");
    // a declared path longer than 256 bytes is cut at the last whole segment
    let long = "n".repeat(200);
    let schema = json!({ "properties": { long.clone(): { "properties": { long.clone(): { "type": "string" } } } } });
    let instance = json!({ long.clone(): { long.clone(): 1 } });
    let (keyword, pointer) = violation(&schema, &instance);
    assert_eq!(keyword, Type);
    assert_eq!(pointer, format!("/{long}"));
}

#[test]
fn a_ref_is_evaluated_in_place() {
    let schema = json!({
        "$defs": { "id": { "type": "string", "minLength": 3 } },
        "properties": { "a": { "$ref": "#/$defs/id" }, "list": { "items": { "$ref": "#/$defs/id" } } }
    });
    valid(&schema, &json!({ "a": "abc", "list": ["abc", "defg"] }));
    invalid(&schema, &json!({ "a": "ab" }), MinLength, "/a");
    invalid(&schema, &json!({ "list": ["abc", 5] }), Type, "/list/1");
}

#[test]
fn keyword_names_are_the_closed_list() {
    let names: Vec<&str> = gateway_schema::Keyword::ALL
        .iter()
        .map(|k| k.as_str())
        .collect();
    assert_eq!(
        names,
        [
            "type",
            "enum",
            "const",
            "minLength",
            "maxLength",
            "pattern",
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
            "minItems",
            "maxItems",
            "minProperties",
            "maxProperties",
            "required",
            "additionalProperties",
            "allOf",
            "anyOf",
            "oneOf",
            "false"
        ]
    );
}

#[test]
fn a_violation_below_an_undeclared_property_keeps_the_declared_path_above_it() {
    let schema = json!({
        "properties": { "rows": { "items": { "additionalProperties": { "type": "string" } } } }
    });
    // `/rows/1` is made of a declared name and an index; the key below it is not shown
    invalid(
        &schema,
        &json!({ "rows": [{ "k": "ok" }, { "client-chosen": 5 }] }),
        AdditionalProperties,
        "/rows/1",
    );
}

#[test]
fn undeclared_properties_are_checked_in_sorted_name_order() {
    // every undeclared value fails, and the report never says which one was seen first
    let schema = json!({ "additionalProperties": { "type": "integer" } });
    let a = violation(&schema, &json!({ "z": "x", "a": "y" }));
    let b = violation(&schema, &json!({ "a": "y", "z": "x" }));
    assert_eq!(a, b);
    assert_eq!(a, (AdditionalProperties, String::new()));
}

#[test]
fn a_hostile_instance_is_cut_by_the_schema_not_by_its_own_depth() {
    use gateway_schema::{ValidateLimits, Verdict};
    // 5,000 levels of nesting, far beyond the default depth limit; the schema has two levels,
    // so the walk has two levels, whatever the instance does. A thread with a very small stack
    // would overflow if the call chain followed the instance.
    let schema = json!({
        "$defs": { "any": { "type": "array" } },
        "properties": { "a": { "$ref": "#/$defs/any" } }
    });
    let compiled = common::compiled(&schema);
    let handle = std::thread::Builder::new()
        .stack_size(192 * 1024)
        .spawn(move || {
            let mut deep = json!([]);
            for _ in 0..5_000 {
                deep = serde_json::Value::Array(vec![deep]);
            }
            // `json!` would serialize the nested value again, recursively; build the map by hand
            let mut map = serde_json::Map::new();
            map.insert("a".to_string(), deep);
            let instance = serde_json::Value::Object(map);
            let verdict = compiled
                .schema
                .validate(&instance, &ValidateLimits::default())
                .verdict;
            // dropping 5,000 nested arrays is the test's own cost, not the validator's
            std::mem::forget(instance);
            verdict
        })
        .unwrap();
    assert_eq!(handle.join().unwrap(), Verdict::Valid);
}

#[test]
fn a_recursive_schema_is_refused_so_no_instance_can_drive_the_walk_deeper() {
    let schema = json!({
        "$defs": { "node": { "properties": { "next": { "$ref": "#/$defs/node" } } } },
        "$ref": "#/$defs/node"
    });
    let rejected = common::rejected(&schema);
    assert_eq!(
        common::problems(&rejected)[0].0,
        gateway_schema::SchemaCode::RefCycle
    );
}

#[test]
fn a_deep_instance_below_the_last_level_of_the_schema_is_not_looked_at() {
    // `items` has no further schema, so what is nested below it asserts nothing
    let schema = json!({ "items": { "type": "array" } });
    let mut deep = json!(1);
    for _ in 0..40 {
        deep = json!([deep]);
    }
    valid(&schema, &json!([deep]));
    invalid(&schema, &json!([1]), Type, "/0");
}

#[test]
fn a_pointer_through_references_and_combinators_is_the_instance_path_only() {
    let schema = json!({
        "$defs": { "leaf": { "type": "string" } },
        "properties": { "list": { "items": { "properties": {
            "name": { "allOf": [{ "$ref": "#/$defs/leaf" }] }
        } } } }
    });
    // the failing branch is inside the allOf, the report stops at the combinator
    invalid(
        &schema,
        &json!({ "list": [{ "name": "a" }, { "name": 1 }] }),
        AllOf,
        "/list/1/name",
    );
}
