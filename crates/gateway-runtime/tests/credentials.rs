//! API key policies in the runtime: a standalone process refuses them, a
//! managed one accepts them, and `accept_last_known` is warned about.

use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_runtime::{
    CAPABILITY_UNAVAILABLE, CREDENTIAL_STALE_ACCEPT, CREDENTIALS_NOT_PERSISTED, Mode,
    credential_cache_warnings, startup_warnings, unavailable_capabilities,
    unavailable_capabilities_in,
};
use serde_json::{Value, json};

fn doc(when_stale: &str) -> Value {
    let path = format!(
        "{}/../../examples/standalone/gateway-minimal.json",
        env!("CARGO_MANIFEST_DIR")
    );
    let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    doc["spec"]["credential_sets"] = json!([
        {"id": "partners", "kind": "api_key", "when_stale": when_stale}
    ]);
    doc["spec"]["policies"] = json!([
        {"id": "key", "kind": "api_key", "credential_set": "partners", "allow_any_authenticated": true}
    ]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["key"]);
    doc
}

fn compile(doc: &Value) -> CompiledConfig {
    let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

#[test]
fn a_standalone_process_refuses_key_sets_and_key_policies() {
    let config = compile(&doc("reject"));
    let problems = unavailable_capabilities(&config);
    let found: Vec<(&str, &str)> = problems
        .iter()
        .map(|p| (p.code, p.pointer.as_str()))
        .collect();
    assert_eq!(
        found,
        [
            (CAPABILITY_UNAVAILABLE, "/spec/credential_sets"),
            (CAPABILITY_UNAVAILABLE, "/spec/policies/0"),
        ]
    );
}

#[test]
fn a_managed_node_accepts_them() {
    let config = compile(&doc("reject"));
    assert!(unavailable_capabilities_in(&config, Mode::Managed).is_empty());
}

#[test]
fn accept_last_known_is_warned_about_and_reject_is_not() {
    let warned = startup_warnings(&compile(&doc("accept_last_known")));
    assert!(
        warned.iter().any(|p| p.code == CREDENTIAL_STALE_ACCEPT
            && p.pointer == "/spec/credential_sets/0/when_stale")
    );
    let quiet = startup_warnings(&compile(&doc("reject")));
    assert!(quiet.iter().all(|p| p.code != CREDENTIAL_STALE_ACCEPT));
}

#[test]
fn key_sets_without_a_cache_are_warned_about() {
    let config = compile(&doc("reject"));
    let warned = credential_cache_warnings(&config, false);
    assert_eq!(warned.len(), 1);
    assert_eq!(warned[0].code, CREDENTIALS_NOT_PERSISTED);
    assert!(credential_cache_warnings(&config, true).is_empty());
    // A document that declares no key set has nothing to forget.
    let mut plain = doc("reject");
    plain["spec"]
        .as_object_mut()
        .unwrap()
        .remove("credential_sets");
    plain["spec"]["policies"] = json!([]);
    plain["spec"]["routes"][0]["policy_ids"] = json!([]);
    assert!(credential_cache_warnings(&compile(&plain), false).is_empty());
}
