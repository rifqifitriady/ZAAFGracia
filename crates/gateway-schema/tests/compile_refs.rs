//! Local `$defs` and `$ref`: resolution, refusal of everything else, cycles and the caps that
//! bound expansion (section 5.2 and 5.3 of the E5 design).

mod common;

use std::time::{Duration, Instant};

use common::{compiled, only_problem, problems, rejected};
use gateway_schema::{SchemaCode, limits};
use serde_json::{Value, json};

fn ref_problem(schema: &Value, code: SchemaCode, pointer: &str) {
    let (got_code, got_pointer, keyword) = only_problem(schema);
    assert_eq!(got_code, code, "{schema}");
    assert_eq!(got_pointer, pointer, "{schema}");
    assert_eq!(keyword.as_deref(), Some("$ref"), "{schema}");
}

#[test]
fn a_local_def_is_resolved_and_counted_where_it_is_used() {
    let schema = json!({
        "$defs": { "id": { "type": "string", "maxLength": 8 } },
        "properties": { "a": { "$ref": "#/$defs/id" }, "b": { "$ref": "#/$defs/id" } }
    });
    let stats = compiled(&schema).schema.stats();
    assert_eq!(stats.refs, 2);
    // root + two expansions of the def; the `$ref` nodes themselves are not schema nodes
    assert_eq!(stats.expanded_nodes, 3);
    assert_eq!(stats.depth, 2);
    assert_eq!(stats.ref_chain, 1);
}

#[test]
fn defs_may_refer_to_each_other_in_any_order() {
    let schema = json!({
        "$ref": "#/$defs/a",
        "$defs": {
            "a": { "items": { "$ref": "#/$defs/b" } },
            "b": { "$ref": "#/$defs/c" },
            "c": { "type": "integer" },
        }
    });
    let stats = compiled(&schema).schema.stats();
    assert_eq!(stats.refs, 3);
    assert_eq!(stats.expanded_nodes, 2);
    assert_eq!(stats.ref_chain, 3);
}

#[test]
fn defs_names_with_slash_and_tilde_are_unescaped() {
    let schema = json!({
        "$defs": { "a/b": { "type": "string" }, "c~d": { "type": "string" } },
        "properties": { "x": { "$ref": "#/$defs/a~1b" }, "y": { "$ref": "#/$defs/c~0d" } }
    });
    assert_eq!(compiled(&schema).schema.stats().refs, 2);
}

#[test]
fn a_slash_in_a_reference_is_a_new_segment_not_part_of_the_name() {
    // `a~1b` names the def `a/b`; the same text with a raw `/` is a path below `a`
    let defs = json!({ "a/b": { "type": "string" } });
    let schema = json!({ "$defs": defs, "properties": { "p": { "$ref": "#/$defs/a/b" } } });
    ref_problem(&schema, SchemaCode::RefUnresolved, "/properties/p/$ref");
}

#[test]
fn a_reference_is_not_percent_decoded_by_the_compiler() {
    // only `~1` and `~0` are read; a fragment still in its URI form names no def, so the
    // importer has to decode it before the schema reaches the compiler
    let defs = json!({ "a b": { "type": "string" }, "a/b": { "type": "string" } });
    for target in ["#/$defs/a%20b", "#/$defs/a%2Fb", "#/$defs/a%7E1b"] {
        let schema = json!({ "$defs": defs, "properties": { "p": { "$ref": target } } });
        ref_problem(&schema, SchemaCode::RefUnresolved, "/properties/p/$ref");
    }
    // the same defs are found by their decoded names
    let schema = json!({ "$defs": defs, "properties": {
        "p": { "$ref": "#/$defs/a b" }, "q": { "$ref": "#/$defs/a~1b" } } });
    assert_eq!(compiled(&schema).schema.stats().refs, 2);
}

#[test]
fn every_reference_outside_the_schema_is_external_and_never_opened() {
    for target in [
        "http://example.test/s.json",
        "https://example.test/s.json#/$defs/a",
        "file:///etc/passwd",
        "other.json",
        "../up.json#/a",
        "urn:uuid:3f1d0c48-6f3a-4f7e-9d0f-1f4f2b7b8f11",
        "//host/path",
        "",
    ] {
        let schema = json!({ "properties": { "a": { "$ref": target } } });
        ref_problem(&schema, SchemaCode::RefExternal, "/properties/a/$ref");
    }
}

#[test]
fn a_local_reference_that_is_not_a_def_is_unresolved() {
    for target in [
        "#",
        "#/",
        "#/$defs/",
        "#/$defs/missing",
        "#/properties/a",
        "#/$defs/a/properties/b",
        "#/components/schemas/Order",
        "#anchor",
    ] {
        let schema = json!({ "$defs": { "a": true }, "properties": { "p": { "$ref": target } } });
        ref_problem(&schema, SchemaCode::RefUnresolved, "/properties/p/$ref");
    }
}

#[test]
fn a_reference_must_be_a_string() {
    let (code, pointer, _) = only_problem(&json!({ "$ref": 3 }));
    assert_eq!((code, pointer.as_str()), (SchemaCode::Invalid, "/$ref"));
}

#[test]
fn a_reference_stands_alone_but_annotations_may_sit_next_to_it() {
    compiled(&json!({
        "$defs": { "a": true },
        "properties": { "p": { "$ref": "#/$defs/a", "title": "t", "description": "d",
                               "x-note": 1, "format": "uuid" } }
    }));
    let (code, pointer, keyword) = only_problem(&json!({
        "$defs": { "a": true },
        "properties": { "p": { "$ref": "#/$defs/a", "maxLength": 3 } }
    }));
    assert_eq!(code, SchemaCode::Invalid);
    assert_eq!(pointer, "/properties/p/maxLength");
    assert_eq!(keyword.as_deref(), Some("maxLength"));
}

#[test]
fn a_sibling_the_subset_does_not_know_is_unsupported_not_invalid() {
    // spec 5.2: any keyword not named in the table is an unsupported assertion
    let (code, pointer, keyword) = only_problem(&json!({
        "$defs": { "a": true },
        "properties": { "p": { "$ref": "#/$defs/a", "not": true } }
    }));
    assert_eq!(code, SchemaCode::UnsupportedKeyword);
    assert_eq!(pointer, "/properties/p/not");
    assert_eq!(keyword.as_deref(), Some("not"));
    // a nested `$defs` is unsupported too, wherever it sits
    let (code, _, keyword) = only_problem(&json!({
        "$defs": { "a": true },
        "properties": { "p": { "$ref": "#/$defs/a", "$defs": {} } }
    }));
    assert_eq!(code, SchemaCode::UnsupportedKeyword);
    assert_eq!(keyword.as_deref(), Some("$defs"));
}

#[test]
fn defs_is_a_root_keyword_with_schema_values() {
    let (code, pointer, keyword) =
        only_problem(&json!({ "properties": { "a": { "$defs": { "x": true } } } }));
    assert_eq!(code, SchemaCode::UnsupportedKeyword);
    assert_eq!(pointer, "/properties/a/$defs");
    assert_eq!(keyword.as_deref(), Some("$defs"));
    let (code, pointer, _) = only_problem(&json!({ "$defs": [] }));
    assert_eq!((code, pointer.as_str()), (SchemaCode::Invalid, "/$defs"));
    let (code, pointer, _) = only_problem(&json!({ "$defs": { "a": 3 } }));
    assert_eq!((code, pointer.as_str()), (SchemaCode::Invalid, "/$defs/a"));
}

#[test]
fn a_def_that_nothing_uses_is_still_checked() {
    let (code, pointer, keyword) = only_problem(&json!({ "$defs": { "unused": { "not": true } } }));
    assert_eq!(code, SchemaCode::UnsupportedKeyword);
    assert_eq!(pointer, "/$defs/unused/not");
    assert_eq!(keyword.as_deref(), Some("not"));
}

#[test]
fn cycles_are_rejected_wherever_they_are() {
    let cases = [
        // a def that refers to itself
        (
            json!({ "$defs": { "a": { "items": { "$ref": "#/$defs/a" } } }, "$ref": "#/$defs/a" }),
            "/$defs/a/items/$ref",
        ),
        // two defs that refer to each other
        (
            json!({ "$defs": { "a": { "items": { "$ref": "#/$defs/b" } },
                               "b": { "items": { "$ref": "#/$defs/a" } } },
                    "properties": { "x": { "$ref": "#/$defs/a" } } }),
            "/$defs/b/items/$ref",
        ),
        // a cycle through allOf
        (
            json!({ "$defs": { "a": { "allOf": [{ "$ref": "#/$defs/a" }] } }, "$ref": "#/$defs/a" }),
            "/$defs/a/allOf/0/$ref",
        ),
        // a def that is nothing but a reference to itself
        (
            json!({ "$defs": { "a": { "$ref": "#/$defs/a" } } }),
            "/$defs/a/$ref",
        ),
        // a cycle in a def that nothing uses
        (
            json!({ "$defs": { "a": { "properties": { "p": { "$ref": "#/$defs/a" } } } } }),
            "/$defs/a/properties/p/$ref",
        ),
    ];
    for (schema, pointer) in cases {
        ref_problem(&schema, SchemaCode::RefCycle, pointer);
    }
}

#[test]
fn references_are_capped_at_100_per_schema() {
    let schema = |n: usize| {
        let props: serde_json::Map<String, Value> = (0..n)
            .map(|i| (format!("p{i:03}"), json!({ "$ref": "#/$defs/t" })))
            .collect();
        json!({ "$defs": { "t": true }, "properties": props })
    };
    assert_eq!(
        compiled(&schema(limits::MAX_REFS)).schema.stats().refs,
        limits::MAX_REFS
    );
    let (code, pointer, keyword) = only_problem(&schema(limits::MAX_REFS + 1));
    assert_eq!(code, SchemaCode::LimitExceeded);
    // the 101st reference in key order
    assert_eq!(pointer, "/properties/p100/$ref");
    assert_eq!(keyword.as_deref(), Some("$ref"));
}

/// `$ref` -> d00 -> d01 -> ... : `hops` references on one path.
fn chain(hops: usize) -> Value {
    let mut defs = serde_json::Map::new();
    for i in 0..hops.saturating_sub(1) {
        defs.insert(
            format!("d{i:02}"),
            json!({ "$ref": format!("#/$defs/d{:02}", i + 1) }),
        );
    }
    defs.insert(
        format!("d{:02}", hops.saturating_sub(1)),
        json!({ "type": "string" }),
    );
    json!({ "$ref": "#/$defs/d00", "$defs": defs })
}

#[test]
fn a_reference_chain_is_capped_at_16_hops() {
    assert_eq!(
        compiled(&chain(limits::MAX_REF_CHAIN))
            .schema
            .stats()
            .ref_chain,
        16
    );
    let (code, pointer, keyword) = only_problem(&chain(limits::MAX_REF_CHAIN + 1));
    assert_eq!(code, SchemaCode::LimitExceeded);
    assert_eq!(pointer, "");
    assert_eq!(keyword.as_deref(), Some("ref_chain"));
}

#[test]
fn a_diamond_of_references_hits_the_node_cap_without_expanding() {
    // d00 = C [d01, d01], d01 = C [d02, d02], ... : 2^40 expansions of the last def, for every
    // combinator
    for combinator in ["allOf", "anyOf", "oneOf"] {
        let levels = 40;
        let mut defs = serde_json::Map::new();
        for i in 0..levels {
            let next = json!({ "$ref": format!("#/$defs/d{:02}", i + 1) });
            defs.insert(
                format!("d{i:02}"),
                json!({ combinator: [next.clone(), next] }),
            );
        }
        defs.insert(format!("d{levels:02}"), json!({ "type": "string" }));
        let schema = json!({ "$ref": "#/$defs/d00", "$defs": defs });
        let started = Instant::now();
        let rejected = rejected(&schema);
        assert!(
            started.elapsed() < Duration::from_secs(2),
            "{combinator}: {:?}",
            started.elapsed()
        );
        let all = problems(&rejected);
        assert!(
            all.iter().any(|(c, p, k)| *c == SchemaCode::LimitExceeded
                && p.is_empty()
                && k.as_deref() == Some("nodes")),
            "{combinator}: {all:?}"
        );
    }
}

#[test]
fn a_very_long_chain_of_defs_is_refused_without_trouble() {
    // 600 defs (about 27 KB, under the size cap), each one only a reference to the next: six
    // times the reference cap and a chain far past the chain cap, so the walk must stop and not
    // recurse 600 levels
    let mut defs = serde_json::Map::new();
    for i in 0..600 {
        defs.insert(
            format!("d{i:04}"),
            json!({ "items": { "$ref": format!("#/$defs/d{:04}", i + 1) } }),
        );
    }
    defs.insert("d0600".to_string(), json!({ "type": "string" }));
    let schema = json!({ "$ref": "#/$defs/d0000", "$defs": defs });
    let all = problems(&rejected(&schema));
    assert!(
        all.iter()
            .any(|(c, _, k)| *c == SchemaCode::LimitExceeded && k.as_deref() == Some("$ref")),
        "{all:?}"
    );
}

#[test]
fn measuring_a_hostile_chain_of_defs_needs_only_a_small_stack() {
    // 99 chained defs (one under the reference cap), each 15 levels of `items` deep: every def is
    // within the depth cap and the document is about 17 KB, yet the references chain far past
    // the chain cap. The walk that measures the expansion must stop at the caps, so refusing
    // this on a 256 KiB stack must not overflow it.
    const DEFS: usize = 99;
    const LEVELS: usize = 15;
    let mut defs = serde_json::Map::new();
    for i in 0..DEFS {
        let mut inner = if i + 1 < DEFS {
            json!({ "$ref": format!("#/$defs/d{}", i + 1) })
        } else {
            json!({ "type": "integer" })
        };
        for _ in 0..LEVELS {
            inner = json!({ "items": inner });
        }
        defs.insert(format!("d{i}"), inner);
    }
    let schema = json!({ "$defs": defs, "$ref": "#/$defs/d0" });
    assert!(serde_json::to_string(&schema).unwrap().len() < limits::MAX_SCHEMA_BYTES);
    let labels = std::thread::Builder::new()
        .stack_size(256 * 1024)
        .spawn(move || {
            problems(&rejected(&schema))
                .into_iter()
                .map(|(code, _, keyword)| (code, keyword))
                .collect::<Vec<_>>()
        })
        .unwrap()
        .join()
        .unwrap();
    // refused for the first cap the walk reaches, and only for the caps that bound expansion
    assert!(!labels.is_empty());
    for (code, keyword) in &labels {
        assert_eq!(*code, SchemaCode::LimitExceeded, "{labels:?}");
        assert!(
            matches!(keyword.as_deref(), Some("depth" | "ref_chain")),
            "{labels:?}"
        );
    }
}

#[test]
fn expanded_depth_counts_through_references() {
    // the def is 10 levels deep and is used 8 levels down: 18 levels after expansion
    let mut def = json!({ "type": "string" });
    for _ in 1..10 {
        def = json!({ "properties": { "a": def } });
    }
    let mut root = json!({ "$ref": "#/$defs/deep" });
    for _ in 1..8 {
        root = json!({ "properties": { "a": root } });
    }
    root["$defs"] = json!({ "deep": def });
    let (code, pointer, keyword) = only_problem(&root);
    assert_eq!(code, SchemaCode::LimitExceeded);
    assert_eq!(pointer, "");
    assert_eq!(keyword.as_deref(), Some("depth"));
}

#[test]
fn a_def_deeper_than_the_source_cap_is_refused_in_the_def() {
    let mut def = json!({ "type": "string" });
    for _ in 0..limits::MAX_SCHEMA_DEPTH {
        def = json!({ "properties": { "a": def } });
    }
    let (code, pointer, keyword) = only_problem(&json!({ "$defs": { "x": def } }));
    assert_eq!(code, SchemaCode::LimitExceeded);
    assert!(pointer.starts_with("/$defs/x/properties/a"), "{pointer}");
    assert_eq!(keyword.as_deref(), Some("depth"));
}

#[test]
fn the_size_cap_counts_the_defs() {
    let big = "a".repeat(limits::MAX_SCHEMA_BYTES);
    let (code, _, keyword) = only_problem(&json!({ "$defs": { "x": { "x-pad": big } } }));
    assert_eq!(code, SchemaCode::LimitExceeded);
    assert_eq!(keyword.as_deref(), Some("size"));
}

#[test]
fn the_pointer_of_a_reference_problem_is_cut_on_a_segment_boundary() {
    // a def of 40 levels is too deep, so nest names instead: 4 levels of 100-byte names put the
    // `$ref` more than 256 bytes down
    let name = "n".repeat(100);
    let mut node = json!({ "$ref": "#/$defs/missing" });
    for _ in 0..4 {
        node = json!({ "properties": { name.clone(): node } });
    }
    let (code, pointer, keyword) = only_problem(&node);
    assert_eq!(code, SchemaCode::RefUnresolved);
    assert_eq!(keyword.as_deref(), Some("$ref"));
    assert!(
        pointer.len() <= limits::MAX_POINTER_BYTES,
        "{}",
        pointer.len()
    );
    assert!(pointer.starts_with("/properties/"), "{pointer}");
    assert!(node.pointer(&pointer).is_some(), "{pointer}");
}

#[test]
fn notes_beside_references_are_capped_like_every_other_note() {
    let props: serde_json::Map<String, Value> = (0..40)
        .map(|i| {
            (
                format!("p{i:02}"),
                json!({ "$ref": "#/$defs/t", "format": format!("f{i}") }),
            )
        })
        .collect();
    let schema = json!({ "$defs": { "t": true }, "properties": props });
    let compiled = compiled(&schema);
    assert_eq!(compiled.notes.len(), limits::MAX_PROBLEMS);
    assert_eq!(compiled.dropped_notes, 40 - limits::MAX_PROBLEMS);
}
