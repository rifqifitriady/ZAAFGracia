mod common;

use common::{run_once, set_out};
use gateway_lua::{
    HeaderMutation, MAX_MUTATIONS, MAX_VALUES_PER_MUTATION, MutationOp, OutputError, PluginFailure,
    RawMutation, is_protected, validate,
};

fn raw(op: &str, name: &str, values: Option<&[&str]>) -> RawMutation {
    RawMutation {
        op: op.into(),
        name: name.into(),
        values: values.map(|v| v.iter().map(|s| s.to_string()).collect()),
    }
}

#[test]
fn set_append_and_remove_are_accepted_and_names_lowercased() {
    let ok = validate(vec![
        raw("set", "X-Gateway", Some(&["zaaf"])),
        raw("append", "x-tag", Some(&["a", "b"])),
        raw("remove", "x-internal", None),
    ])
    .unwrap();
    assert_eq!(
        ok,
        vec![
            HeaderMutation {
                op: MutationOp::Set,
                name: "x-gateway".into(),
                values: vec!["zaaf".into()]
            },
            HeaderMutation {
                op: MutationOp::Append,
                name: "x-tag".into(),
                values: vec!["a".into(), "b".into()]
            },
            HeaderMutation {
                op: MutationOp::Remove,
                name: "x-internal".into(),
                values: vec![]
            },
        ]
    );
}

#[test]
fn protected_headers_are_refused() {
    for name in [
        "host",
        "Host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "proxy-connection",
        "te",
        "trailer",
        "upgrade",
        "expect",
        "authorization",
        "proxy-authorization",
        "cookie",
        "forwarded",
        "x-forwarded-for",
        "X-Forwarded-Proto",
        "x-forwarded-anything",
        "x-real-ip",
        "x-request-id",
    ] {
        assert!(is_protected(name), "{name}");
        for op in ["set", "append"] {
            assert_eq!(
                validate(vec![raw(op, name, Some(&["v"]))]),
                Err(OutputError("mutation targets a protected header")),
                "{op} {name}"
            );
        }
        assert!(
            validate(vec![raw("remove", name, None)]).is_err(),
            "remove {name}"
        );
    }
    assert!(!is_protected("x-gateway"));
}

#[test]
fn values_with_control_or_non_ascii_bytes_are_refused() {
    for value in [
        "a\r\nx-evil: 1",
        "a\nb",
        "a\rb",
        "a\0b",
        "a\u{7f}",
        "caf\u{e9}",
        "\u{1}",
    ] {
        assert!(
            validate(vec![raw("set", "x-v", Some(&[value]))]).is_err(),
            "{value:?}"
        );
    }
    assert!(validate(vec![raw("set", "x-v", Some(&["a b\tc ~!"]))]).is_ok());
}

#[test]
fn invalid_names_ops_and_shapes_are_refused() {
    for name in ["", "x y", ":authority", "x:y", "x\r\n", "é"] {
        assert!(
            validate(vec![raw("set", name, Some(&["v"]))]).is_err(),
            "{name:?}"
        );
    }
    assert!(validate(vec![raw("replace", "x-a", Some(&["v"]))]).is_err());
    assert!(validate(vec![raw("set", "x-a", None)]).is_err());
    assert!(validate(vec![raw("set", "x-a", Some(&[]))]).is_err());
    assert!(validate(vec![raw("remove", "x-a", Some(&["v"]))]).is_err());
    let long_name = "x".repeat(129);
    assert!(validate(vec![raw("set", &long_name, Some(&["v"]))]).is_err());
}

#[test]
fn counts_and_sizes_are_bounded() {
    let many: Vec<_> = (0..=MAX_MUTATIONS)
        .map(|i| raw("set", &format!("x-{i}"), Some(&["v"])))
        .collect();
    assert!(validate(many).is_err());
    let values: Vec<&str> = vec!["v"; MAX_VALUES_PER_MUTATION + 1];
    assert!(validate(vec![raw("set", "x-a", Some(&values))]).is_err());
    let long_value = "v".repeat(4097);
    assert!(validate(vec![raw("set", "x-a", Some(&[&long_value]))]).is_err());
    // 5 x 4000 bytes > 16 KiB in total.
    let chunk = "v".repeat(4000);
    let big: Vec<_> = (0..5)
        .map(|i| raw("set", &format!("x-{i}"), Some(&[chunk.as_str()])))
        .collect();
    assert!(validate(big).is_err());
}

fn invalid(script: &str) {
    let result = run_once(script);
    assert!(
        matches!(result, Err(PluginFailure::InvalidOutput(_))),
        "{result:?} for {script}"
    );
}

#[test]
fn malformed_results_from_scripts_are_invalid_output() {
    invalid("return 42");
    invalid("return {}");
    invalid("return { before_upstream = 'not a function' }");
    invalid("return { before_upstream = function() return 'x' end }");
    invalid("return { before_upstream = function() return { action = 'reject' } end }");
    invalid("return { before_upstream = function() return { extra = true } end }");
    invalid(
        "return { before_upstream = function() return { request_header_mutations = 'x' } end }",
    );
    invalid(
        "return { before_upstream = function() return { request_header_mutations = { [2] = {} } } end }",
    );
    invalid(
        "return { before_upstream = function() return { request_header_mutations = { { op = 'set', name = 'x-a', values = { 1 } } } } end }",
    );
    invalid(
        "return { before_upstream = function() return { request_header_mutations = { { op = 'set', name = 'x-a', values = { 'v' }, extra = 1 } } } end }",
    );
    invalid(&set_out("'a\\r\\nb'"));
    invalid(
        "return { before_upstream = function() return { request_header_mutations = { { op = 'set', name = 'host', values = { 'evil' } } } } end }",
    );
}

#[test]
fn an_empty_result_and_explicit_continue_are_valid() {
    assert_eq!(
        run_once("return { before_upstream = function() return {} end }"),
        Ok(vec![])
    );
    assert_eq!(
        run_once(
            "return { before_upstream = function() return { action = 'continue', request_header_mutations = {} } end }"
        ),
        Ok(vec![])
    );
}
