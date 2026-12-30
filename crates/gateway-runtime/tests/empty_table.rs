//! A Gateway whose routes are not attached yet reaches the runtime as an
//! empty route and backend table (Kubernetes source). It must prepare, warn
//! with `NO_ROUTES`, and select no route.

use gateway_config::{
    CompileContext, CompiledConfig, RequestMeta, compile_config, parse_config_in, select_route,
};
use gateway_runtime::{NO_ROUTES, Snapshot, startup_warnings};
use serde_json::Value;

fn empty_table() -> CompiledConfig {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../examples/standalone/gateway-minimal.json"
    );
    let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    doc["spec"]["backends"] = Value::Array(Vec::new());
    doc["spec"]["routes"] = Value::Array(Vec::new());
    let context = CompileContext::kubernetes();
    let native = parse_config_in(&serde_json::to_vec(&doc).unwrap(), &context).unwrap();
    compile_config(native, &context).unwrap()
}

#[test]
fn an_empty_table_prepares_a_snapshot() {
    Snapshot::prepare(empty_table(), 1).expect("an empty table is a valid generation");
}

#[test]
fn an_empty_table_warns_and_selects_nothing() {
    let config = empty_table();
    let warnings = startup_warnings(&config);
    assert_eq!(
        warnings
            .iter()
            .map(|w| (w.code, w.pointer.as_str()))
            .collect::<Vec<_>>(),
        vec![(NO_ROUTES, "/spec/routes")]
    );
    let request = RequestMeta::new("api.localhost", "GET", "/api").unwrap();
    assert!(select_route(&config, &request).is_none());
}
