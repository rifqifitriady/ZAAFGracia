mod common;

use gateway_config::{
    CompileContext, SECRET_MISSING, SECRET_UNREFERENCED, Secret, SecretBundle, SecretEntry,
    check_refs, compile_config, parse_config,
};
use serde_json::json;

fn entry(id: &str) -> SecretEntry {
    SecretEntry {
        id: id.into(),
        version: "1".into(),
        media_type: "application/x-pem-file".into(),
        sha256: [0; 32],
        value: Secret::new(b"fake".to_vec()),
    }
}

fn compiled(tls: serde_json::Value) -> gateway_config::CompiledConfig {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] = tls;
    let native = parse_config(&common::bytes(&doc)).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

fn seen(problems: &[gateway_config::Problem]) -> Vec<(&'static str, &str)> {
    problems
        .iter()
        .map(|p| (p.code, p.pointer.as_str()))
        .collect()
}

#[test]
fn every_reference_is_found_and_every_secret_is_used() {
    let config = compiled(json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" }));
    let ok = SecretBundle::from_entries(vec![entry("edge-cert"), entry("edge-key")]).unwrap();
    assert!(check_refs(&config, &ok).is_empty());

    let missing = SecretBundle::from_entries(vec![entry("edge-cert")]).unwrap();
    assert_eq!(
        seen(&check_refs(&config, &missing)),
        [(SECRET_MISSING, "/spec/listeners/0/tls/private_key_ref")]
    );

    let none = SecretBundle::empty();
    assert_eq!(
        seen(&check_refs(&config, &none)),
        [
            (SECRET_MISSING, "/spec/listeners/0/tls/certificate_ref"),
            (SECRET_MISSING, "/spec/listeners/0/tls/private_key_ref"),
        ]
    );

    let extra =
        SecretBundle::from_entries(vec![entry("edge-cert"), entry("edge-key"), entry("stray")])
            .unwrap();
    assert_eq!(
        seen(&check_refs(&config, &extra)),
        [(SECRET_UNREFERENCED, "/secrets/stray")]
    );
}

#[test]
fn a_plaintext_listener_references_nothing_whatever_its_document_names() {
    // Compilation keeps `tls` for HTTPS listeners only, so references written
    // on an HTTP listener are not references: the bundle entries they would
    // name are unreferenced, and the control plane counts the same way.
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    let native = parse_config(&common::bytes(&doc)).unwrap();
    let config = compile_config(native, &CompileContext::standalone()).unwrap();
    assert!(check_refs(&config, &SecretBundle::empty()).is_empty());
    let both = SecretBundle::from_entries(vec![entry("edge-cert"), entry("edge-key")]).unwrap();
    assert_eq!(
        check_refs(&config, &both)
            .iter()
            .map(|p| p.pointer.as_str())
            .collect::<Vec<_>>(),
        ["/secrets/edge-cert", "/secrets/edge-key"]
    );
}

#[test]
fn files_reference_nothing_so_any_secret_is_unreferenced() {
    let config = compiled(json!({ "certificate_file": "/c.pem", "private_key_file": "/k.pem" }));
    assert!(check_refs(&config, &SecretBundle::empty()).is_empty());
    let one = SecretBundle::from_entries(vec![entry("stray")]).unwrap();
    assert_eq!(check_refs(&config, &one).len(), 1);
}
