mod common;

use gateway_config::{
    CompileContext, ConfigSource, RequestMeta, codes, compile_config, parse_config,
    parse_config_in, select_route,
};
use serde_json::{Value, json};

/// A Gateway without attached routes: listeners only, empty route and backend
/// tables, which is what the Kubernetes controller sends until routes exist.
fn empty_table() -> Value {
    let mut doc = common::minimal();
    doc["spec"]["backends"] = json!([]);
    doc["spec"]["routes"] = json!([]);
    doc
}

fn pointers(error: gateway_config::ConfigError) -> Vec<(&'static str, String)> {
    error
        .problems
        .into_iter()
        .map(|p| (p.code, p.pointer))
        .collect()
}

#[test]
fn contexts_name_their_source() {
    assert_eq!(
        CompileContext::standalone().source(),
        ConfigSource::Standalone
    );
    assert_eq!(CompileContext::managed().source(), ConfigSource::Managed);
    assert_eq!(
        CompileContext::kubernetes().source(),
        ConfigSource::Kubernetes
    );
    assert!(!CompileContext::standalone().allows_empty_tables());
    assert!(!CompileContext::managed().allows_empty_tables());
    assert!(CompileContext::kubernetes().allows_empty_tables());
}

#[test]
fn standalone_and_managed_still_refuse_an_empty_table() {
    let bytes = common::bytes(&empty_table());
    let standalone = pointers(parse_config(&bytes).unwrap_err());
    assert!(standalone.contains(&(codes::SCHEMA_VIOLATION, "/spec/backends".to_string())));
    assert!(standalone.contains(&(codes::SCHEMA_VIOLATION, "/spec/routes".to_string())));
    let managed = pointers(parse_config_in(&bytes, &CompileContext::managed()).unwrap_err());
    assert_eq!(managed, standalone);
}

#[test]
fn the_kubernetes_source_accepts_an_empty_table() {
    let bytes = common::bytes(&empty_table());
    let context = CompileContext::kubernetes();
    let native = parse_config_in(&bytes, &context).expect("empty tables are valid there");
    let compiled = compile_config(native, &context).expect("and compile");
    assert!(compiled.routes.is_empty());
    assert!(compiled.backends.is_empty());
    assert!(compiled.order.is_empty());
    assert_eq!(compiled.listeners.len(), 1);
}

#[test]
fn an_empty_table_selects_no_route() {
    let bytes = common::bytes(&empty_table());
    let context = CompileContext::kubernetes();
    let compiled = compile_config(parse_config_in(&bytes, &context).unwrap(), &context).unwrap();
    let request = RequestMeta::new("api.localhost", "GET", "/api").unwrap();
    assert!(select_route(&compiled, &request).is_none());
}

#[test]
fn the_kubernetes_source_still_needs_a_listener() {
    let mut doc = empty_table();
    doc["spec"]["listeners"] = json!([]);
    let error = parse_config_in(&common::bytes(&doc), &CompileContext::kubernetes()).unwrap_err();
    assert_eq!(
        pointers(error),
        vec![(codes::SCHEMA_VIOLATION, "/spec/listeners".to_string())]
    );
}

#[test]
fn the_kubernetes_source_keeps_every_other_rule() {
    let mut doc = empty_table();
    doc["spec"]["limits"]["max_in_flight"] = json!(0);
    let error = parse_config_in(&common::bytes(&doc), &CompileContext::kubernetes()).unwrap_err();
    assert_eq!(
        pointers(error),
        vec![(
            codes::SCHEMA_VIOLATION,
            "/spec/limits/max_in_flight".to_string()
        )]
    );
}
