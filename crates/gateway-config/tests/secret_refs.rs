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

fn compiled_with_client_ca(
    tls: serde_json::Value,
    client_auth: serde_json::Value,
) -> gateway_config::CompiledConfig {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] = tls;
    doc["spec"]["listeners"][0]["client_auth"] = client_auth;
    let native = parse_config(&common::bytes(&doc)).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

#[test]
fn a_client_ca_reference_is_found_and_its_secret_is_used() {
    let config = compiled_with_client_ca(
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" }),
        json!({ "ca_ref": "client-ca" }),
    );
    let ok = SecretBundle::from_entries(vec![
        entry("edge-cert"),
        entry("edge-key"),
        entry("client-ca"),
    ])
    .unwrap();
    assert!(check_refs(&config, &ok).is_empty());

    let without_ca =
        SecretBundle::from_entries(vec![entry("edge-cert"), entry("edge-key")]).unwrap();
    assert_eq!(
        seen(&check_refs(&config, &without_ca)),
        [(SECRET_MISSING, "/spec/listeners/0/client_auth/ca_ref")]
    );

    let extra = SecretBundle::from_entries(vec![
        entry("edge-cert"),
        entry("edge-key"),
        entry("client-ca"),
        entry("stray"),
    ])
    .unwrap();
    assert_eq!(
        seen(&check_refs(&config, &extra)),
        [(SECRET_UNREFERENCED, "/secrets/stray")]
    );
}

#[test]
fn a_client_ca_reference_counts_when_the_listener_certificate_comes_from_files() {
    let config = compiled_with_client_ca(
        json!({ "certificate_file": "/c.pem", "private_key_file": "/k.pem" }),
        json!({ "ca_ref": "client-ca" }),
    );
    let only_ca = SecretBundle::from_entries(vec![entry("client-ca")]).unwrap();
    assert!(check_refs(&config, &only_ca).is_empty());
    assert_eq!(
        seen(&check_refs(&config, &SecretBundle::empty())),
        [(SECRET_MISSING, "/spec/listeners/0/client_auth/ca_ref")]
    );
}

#[test]
fn a_client_ca_file_references_nothing_so_a_pinned_ca_secret_is_unreferenced() {
    let config = compiled_with_client_ca(
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" }),
        json!({ "ca_file": "/c.pem" }),
    );
    let pinned = SecretBundle::from_entries(vec![
        entry("edge-cert"),
        entry("edge-key"),
        entry("client-ca"),
    ])
    .unwrap();
    assert_eq!(
        seen(&check_refs(&config, &pinned)),
        [(SECRET_UNREFERENCED, "/secrets/client-ca")]
    );
}

fn compiled_with_introspection(client_auth: serde_json::Value) -> gateway_config::CompiledConfig {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([{
        "id": "intro",
        "kind": "introspection",
        "endpoint": "https://idp.example.test/oauth2/introspect",
        "issuer": "https://idp.example.test",
        "audience": "orders",
        "client_auth": client_auth,
        "allow_any_authenticated": true
    }]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["intro"]);
    let native = parse_config(&common::bytes(&doc)).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

#[test]
fn the_client_secret_of_an_introspection_policy_is_found_and_its_secret_is_used() {
    let config = compiled_with_introspection(json!({
        "type": "client_secret_basic",
        "client_id": "gateway",
        "client_secret_ref": "idp-client-secret"
    }));
    let ok = SecretBundle::from_entries(vec![entry("idp-client-secret")]).unwrap();
    assert!(check_refs(&config, &ok).is_empty());

    assert_eq!(
        seen(&check_refs(&config, &SecretBundle::empty())),
        [(
            SECRET_MISSING,
            "/spec/policies/0/client_auth/client_secret_ref"
        )]
    );

    let extra =
        SecretBundle::from_entries(vec![entry("idp-client-secret"), entry("stray")]).unwrap();
    assert_eq!(
        seen(&check_refs(&config, &extra)),
        [(SECRET_UNREFERENCED, "/secrets/stray")]
    );
}

#[test]
fn the_token_of_an_introspection_policy_is_found_and_its_secret_is_used() {
    let config = compiled_with_introspection(json!({ "type": "bearer", "token_ref": "idp-token" }));
    let ok = SecretBundle::from_entries(vec![entry("idp-token")]).unwrap();
    assert!(check_refs(&config, &ok).is_empty());
    assert_eq!(
        seen(&check_refs(&config, &SecretBundle::empty())),
        [(SECRET_MISSING, "/spec/policies/0/client_auth/token_ref")]
    );
}

#[test]
fn introspection_references_and_listener_references_are_checked_together() {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    doc["spec"]["listeners"][0]["client_auth"] = json!({ "ca_ref": "client-ca" });
    doc["spec"]["policies"] = json!([{
        "id": "intro",
        "kind": "introspection",
        "endpoint": "https://idp.example.test/oauth2/introspect",
        "issuer": "https://idp.example.test",
        "audience": "orders",
        "client_auth": { "type": "bearer", "token_ref": "idp-token" },
        "allow_any_authenticated": true
    }]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["intro"]);
    let native = parse_config(&common::bytes(&doc)).unwrap();
    let config = compile_config(native, &CompileContext::standalone()).unwrap();

    let all = SecretBundle::from_entries(vec![
        entry("edge-cert"),
        entry("edge-key"),
        entry("client-ca"),
        entry("idp-token"),
    ])
    .unwrap();
    assert!(check_refs(&config, &all).is_empty());

    assert_eq!(
        seen(&check_refs(&config, &SecretBundle::empty())),
        [
            (SECRET_MISSING, "/spec/listeners/0/tls/certificate_ref"),
            (SECRET_MISSING, "/spec/listeners/0/tls/private_key_ref"),
            (SECRET_MISSING, "/spec/listeners/0/client_auth/ca_ref"),
            (SECRET_MISSING, "/spec/policies/0/client_auth/token_ref"),
        ]
    );
}
