//! Startup loading of listener certificates and upstream CA bundles.

use std::path::Path;

use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_config::{SECRET_MISSING, Secret, SecretBundle, SecretEntry};
use gateway_runtime::{
    ListenerCerts, Snapshot, TLS_INVALID, TLS_UNAVAILABLE, listener_tls, listener_tls_with,
};
use openssl::asn1::Asn1Time;
use openssl::ec::{EcGroup, EcKey};
use openssl::hash::MessageDigest;
use openssl::nid::Nid;
use openssl::pkey::{PKey, Private};
use openssl::symm::Cipher;
use openssl::x509::{X509, X509NameBuilder};
use serde_json::{Value, json};

fn key() -> PKey<Private> {
    let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
    PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap()
}

/// Self-signed certificate for `api.localhost`, valid from `from` to `to`
/// (seconds relative to now).
fn certificate(key: &PKey<Private>, from: i64, to: i64) -> X509 {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    let mut name = X509NameBuilder::new().unwrap();
    name.append_entry_by_text("CN", "api.localhost").unwrap();
    let name = name.build();
    let mut builder = X509::builder().unwrap();
    builder.set_version(2).unwrap();
    builder.set_subject_name(&name).unwrap();
    builder.set_issuer_name(&name).unwrap();
    builder.set_pubkey(key).unwrap();
    builder
        .set_not_before(&Asn1Time::from_unix(now + from).unwrap())
        .unwrap();
    builder
        .set_not_after(&Asn1Time::from_unix(now + to).unwrap())
        .unwrap();
    builder.sign(key, MessageDigest::sha256()).unwrap();
    builder.build()
}

fn write(dir: &Path, name: &str, bytes: &[u8]) -> String {
    let path = dir.join(name);
    std::fs::write(&path, bytes).unwrap();
    path.to_str().unwrap().to_string()
}

fn temp_dir(test: &str) -> std::path::PathBuf {
    let dir = std::env::temp_dir().join(format!("gw-tls-{}-{test}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn minimal() -> Value {
    let path = format!(
        "{}/../../examples/standalone/gateway-minimal.json",
        env!("CARGO_MANIFEST_DIR")
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn compile(doc: &Value) -> CompiledConfig {
    let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

fn https_config(cert: &str, key: &str) -> CompiledConfig {
    let mut doc = minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": cert, "private_key_file": key });
    compile(&doc)
}

fn listener_problem(cert: &str, key: &str) -> gateway_config::Problem {
    match listener_tls(&https_config(cert, key).listeners) {
        Ok(_) => panic!("expected a TLS problem"),
        Err(problem) => problem,
    }
}

#[test]
fn valid_certificate_and_key_load() {
    let dir = temp_dir("valid");
    let k = key();
    let cert = write(
        &dir,
        "cert.pem",
        &certificate(&k, -60, 86_400).to_pem().unwrap(),
    );
    let key = write(&dir, "key.pem", &k.private_key_to_pem_pkcs8().unwrap());
    let settings = listener_tls(&https_config(&cert, &key).listeners).unwrap();
    assert_eq!(settings.len(), 1);
    assert!(settings[0].is_some());
}

#[test]
fn plaintext_listeners_have_no_tls_settings() {
    let settings = listener_tls(&compile(&minimal()).listeners).unwrap();
    assert!(settings[0].is_none());
}

#[test]
fn missing_certificate_is_unavailable_without_echoing_the_path() {
    let dir = temp_dir("missing");
    let missing = dir.join("secret-name.pem");
    let problem = listener_problem(missing.to_str().unwrap(), missing.to_str().unwrap());
    assert_eq!(problem.code, TLS_UNAVAILABLE);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_file");
    assert!(
        !problem.message.contains("secret-name"),
        "{}",
        problem.message
    );
}

#[test]
fn garbage_certificate_is_invalid() {
    let dir = temp_dir("garbage");
    let cert = write(&dir, "cert.pem", b"not a certificate");
    let key = write(&dir, "key.pem", &key().private_key_to_pem_pkcs8().unwrap());
    let problem = listener_problem(&cert, &key);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_file");
}

#[test]
fn garbage_key_is_invalid_and_never_echoed() {
    let dir = temp_dir("garbage-key");
    let k = key();
    let cert = write(
        &dir,
        "cert.pem",
        &certificate(&k, -60, 86_400).to_pem().unwrap(),
    );
    let key = write(
        &dir,
        "key.pem",
        concat!("-----BEGIN PRI", "VATE KEY-----\nc2VjcmV0\n").as_bytes(),
    );
    let problem = listener_problem(&cert, &key);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/private_key_file");
    assert!(!problem.message.contains("c2VjcmV0"));
}

#[test]
fn encrypted_key_fails_without_prompting_and_never_echoes_secrets() {
    let dir = temp_dir("encrypted-key");
    let k = key();
    let cert = write(
        &dir,
        "cert.pem",
        &certificate(&k, -60, 86_400).to_pem().unwrap(),
    );
    let pem = k
        .private_key_to_pem_pkcs8_passphrase(Cipher::aes_256_cbc(), b"secret")
        .unwrap();
    let key = write(&dir, "key.pem", &pem);
    let problem = listener_problem(&cert, &key);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/private_key_file");
    assert!(!problem.message.contains(&key), "{}", problem.message);
    assert!(!problem.message.contains("secret"), "{}", problem.message);
}

#[test]
fn expired_certificate_is_invalid() {
    let dir = temp_dir("expired");
    let k = key();
    let cert = write(
        &dir,
        "cert.pem",
        &certificate(&k, -172_800, -86_400).to_pem().unwrap(),
    );
    let key = write(&dir, "key.pem", &k.private_key_to_pem_pkcs8().unwrap());
    let problem = listener_problem(&cert, &key);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_file");
    assert_eq!(problem.message, "certificate has expired");
}

#[test]
fn key_that_does_not_match_the_certificate_is_invalid() {
    let dir = temp_dir("mismatch");
    let cert = write(
        &dir,
        "cert.pem",
        &certificate(&key(), -60, 86_400).to_pem().unwrap(),
    );
    let other = write(&dir, "key.pem", &key().private_key_to_pem_pkcs8().unwrap());
    let problem = listener_problem(&cert, &other);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/private_key_file");
    assert_eq!(
        problem.message,
        "private key does not match the certificate"
    );
}

fn backend_ca_config(ca_file: &str) -> CompiledConfig {
    let mut doc = minimal();
    doc["spec"]["backends"][0]["tls"] =
        json!({ "enabled": true, "server_name": "echo.internal", "ca_file": ca_file });
    compile(&doc)
}

#[test]
fn backend_ca_bundle_is_loaded_into_the_snapshot() {
    let dir = temp_dir("ca");
    let ca = write(
        &dir,
        "ca.pem",
        &certificate(&key(), -60, 86_400).to_pem().unwrap(),
    );
    let snapshot = Snapshot::prepare(backend_ca_config(&ca), 1).unwrap();
    let route = &snapshot.config().routes[0];
    assert_eq!(snapshot.pick(route).unwrap().ca.map(|ca| ca.len()), Some(1));
}

#[test]
fn missing_or_garbage_ca_file_fails_prepare() {
    let dir = temp_dir("bad-ca");
    let missing = dir.join("missing.pem");
    let problem = Snapshot::prepare(backend_ca_config(missing.to_str().unwrap()), 1).unwrap_err();
    assert_eq!(problem.code, TLS_UNAVAILABLE);
    assert_eq!(problem.pointer, "/spec/backends/0/tls/ca_file");
    assert!(
        !problem.message.contains("missing.pem"),
        "{}",
        problem.message
    );

    let garbage = write(&dir, "garbage.pem", b"not a bundle");
    let problem = Snapshot::prepare(backend_ca_config(&garbage), 1).unwrap_err();
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/backends/0/tls/ca_file");
    assert!(!problem.message.contains(&garbage), "{}", problem.message);
    assert!(
        !problem.message.contains("garbage.pem"),
        "{}",
        problem.message
    );
}

fn entry(id: &str, pem: Vec<u8>) -> SecretEntry {
    SecretEntry {
        id: id.into(),
        version: "1".into(),
        media_type: "application/x-pem-file".into(),
        sha256: openssl::sha::sha256(&pem),
        value: Secret::new(pem),
    }
}

fn refs_config() -> CompiledConfig {
    let mut doc = minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    compile(&doc)
}

fn bundle(k: &PKey<Private>, from: i64, to: i64) -> SecretBundle {
    SecretBundle::from_entries(vec![
        entry("edge-cert", certificate(k, from, to).to_pem().unwrap()),
        entry("edge-key", k.private_key_to_pem_pkcs8().unwrap()),
    ])
    .unwrap()
}

fn fingerprint(certs: &ListenerCerts, listener: &str) -> Vec<u8> {
    certs.current(listener).unwrap().chain[0]
        .digest(MessageDigest::sha256())
        .unwrap()
        .to_vec()
}

/// The problem of a reference listener built from `bundle`.
fn reference_problem(bundle: &SecretBundle, certs: &ListenerCerts) -> gateway_config::Problem {
    match listener_tls_with(&refs_config().listeners, bundle, certs) {
        Ok(_) => panic!("expected a problem"),
        Err(problem) => problem,
    }
}

#[test]
fn a_listener_by_reference_gets_settings_and_a_registered_cell() {
    let certs = ListenerCerts::default();
    let k = key();
    let config = refs_config();
    let settings = listener_tls_with(&config.listeners, &bundle(&k, -60, 86_400), &certs).unwrap();
    assert!(settings[0].is_some());
    assert_eq!(certs.not_after().len(), 1);
    assert_eq!(certs.not_after()[0].0, config.listeners[0].id);
}

#[test]
fn a_reference_problem_names_the_pointer_and_never_the_material() {
    let certs = ListenerCerts::default();
    let k = key();
    // Expired.
    let problem = reference_problem(&bundle(&k, -3600, -60), &certs);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_ref");
    assert_eq!(problem.message, "certificate has expired");
    // The key of another certificate.
    let other = key();
    let mixed = SecretBundle::from_entries(vec![
        entry("edge-cert", certificate(&k, -60, 86_400).to_pem().unwrap()),
        entry("edge-key", other.private_key_to_pem_pkcs8().unwrap()),
    ])
    .unwrap();
    let problem = reference_problem(&mixed, &certs);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/private_key_ref");
    assert!(!format!("{problem:?}").contains("BEGIN"));
    // Nothing was registered by the failures.
    assert!(certs.not_after().is_empty());
}

#[test]
fn a_garbage_or_encrypted_secret_is_invalid_at_its_own_pointer_and_never_echoed() {
    let certs = ListenerCerts::default();
    let k = key();
    let garbage_cert = SecretBundle::from_entries(vec![
        entry("edge-cert", b"cert-canary not pem".to_vec()),
        entry("edge-key", k.private_key_to_pem_pkcs8().unwrap()),
    ])
    .unwrap();
    let problem = reference_problem(&garbage_cert, &certs);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_ref");
    assert_eq!(
        problem.message,
        "the certificate secret is not a PEM certificate chain"
    );
    assert!(!format!("{problem:?}").contains("canary"));

    let garbage_key = SecretBundle::from_entries(vec![
        entry("edge-cert", certificate(&k, -60, 86_400).to_pem().unwrap()),
        entry("edge-key", b"key-canary not pem".to_vec()),
    ])
    .unwrap();
    let problem = reference_problem(&garbage_key, &certs);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/private_key_ref");
    assert_eq!(
        problem.message,
        "the private key secret is not an unencrypted PEM private key"
    );
    assert!(!format!("{problem:?}").contains("canary"));

    let encrypted = SecretBundle::from_entries(vec![
        entry("edge-cert", certificate(&k, -60, 86_400).to_pem().unwrap()),
        entry(
            "edge-key",
            k.private_key_to_pem_pkcs8_passphrase(Cipher::aes_256_cbc(), b"phrase-canary")
                .unwrap(),
        ),
    ])
    .unwrap();
    let problem = reference_problem(&encrypted, &certs);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/private_key_ref");
    assert!(!format!("{problem:?}").contains("canary"));
}

#[test]
fn a_reference_with_no_bundle_yet_is_a_missing_secret_at_the_reference_that_is_absent() {
    let certs = ListenerCerts::default();
    // The file-only wrapper has an empty bundle.
    let problem = match listener_tls(&refs_config().listeners) {
        Ok(_) => panic!("expected a problem"),
        Err(problem) => problem,
    };
    assert_eq!(problem.code, SECRET_MISSING);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_ref");

    let problem = reference_problem(&SecretBundle::empty(), &certs);
    assert_eq!(problem.code, SECRET_MISSING);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_ref");

    let k = key();
    let only_cert = SecretBundle::from_entries(vec![entry(
        "edge-cert",
        certificate(&k, -60, 86_400).to_pem().unwrap(),
    )])
    .unwrap();
    let problem = reference_problem(&only_cert, &certs);
    assert_eq!(problem.code, SECRET_MISSING);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/private_key_ref");

    let only_key = SecretBundle::from_entries(vec![entry(
        "edge-key",
        k.private_key_to_pem_pkcs8().unwrap(),
    )])
    .unwrap();
    let problem = reference_problem(&only_key, &certs);
    assert_eq!(problem.code, SECRET_MISSING);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_ref");
    assert!(certs.not_after().is_empty());
}

#[test]
fn a_staged_leaf_is_served_only_after_commit_and_a_refused_one_changes_nothing() {
    let certs = ListenerCerts::default();
    let (first, second) = (key(), key());
    let config = refs_config();
    listener_tls_with(&config.listeners, &bundle(&first, -60, 86_400), &certs).unwrap();
    let before = fingerprint(&certs, "http");

    let staged = certs.stage(&config, &bundle(&second, -60, 86_400)).unwrap();
    assert_eq!(
        fingerprint(&certs, "http"),
        before,
        "staging serves nothing yet"
    );
    drop(staged);
    assert_eq!(
        fingerprint(&certs, "http"),
        before,
        "a dropped stage changes nothing"
    );

    let bad = certs
        .stage(&config, &bundle(&second, -3600, -60))
        .unwrap_err();
    assert_eq!(bad[0].code, TLS_INVALID);
    assert_eq!(fingerprint(&certs, "http"), before);

    certs
        .stage(&config, &bundle(&second, -60, 86_400))
        .unwrap()
        .commit();
    assert_ne!(fingerprint(&certs, "http"), before);
}

#[test]
fn staging_without_the_secrets_is_refused_and_changes_nothing() {
    let certs = ListenerCerts::default();
    let config = refs_config();
    listener_tls_with(&config.listeners, &bundle(&key(), -60, 86_400), &certs).unwrap();
    let before = fingerprint(&certs, "http");
    let problems = certs.stage(&config, &SecretBundle::empty()).unwrap_err();
    assert_eq!(problems[0].code, SECRET_MISSING);
    assert_eq!(problems[0].pointer, "/spec/listeners/0/tls/certificate_ref");
    assert_eq!(fingerprint(&certs, "http"), before);
}

#[test]
fn staging_a_listener_that_was_never_registered_is_refused() {
    let certs = ListenerCerts::default();
    let config = refs_config();
    let problems = certs
        .stage(&config, &bundle(&key(), -60, 86_400))
        .unwrap_err();
    assert_eq!(problems[0].code, gateway_runtime::RESTART_REQUIRED);
}

#[test]
fn a_file_listener_has_nothing_to_stage() {
    let certs = ListenerCerts::default();
    let config = https_config("/c.pem", "/k.pem");
    certs
        .stage(&config, &SecretBundle::empty())
        .unwrap()
        .commit();
    assert!(certs.not_after().is_empty());
}

/// Two reference listeners: `http` (edge-cert, edge-key) and `second`
/// (second-cert, second-key).
fn two_refs_config() -> CompiledConfig {
    let mut doc = minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    let mut second = doc["spec"]["listeners"][0].clone();
    second["id"] = json!("second");
    second["address"] = json!("127.0.0.1:8081");
    second["tls"] = json!({ "certificate_ref": "second-cert", "private_key_ref": "second-key" });
    doc["spec"]["listeners"]
        .as_array_mut()
        .unwrap()
        .push(second);
    compile(&doc)
}

fn two_bundle(first: &PKey<Private>, second: &PKey<Private>) -> SecretBundle {
    SecretBundle::from_entries(vec![
        entry(
            "edge-cert",
            certificate(first, -60, 86_400).to_pem().unwrap(),
        ),
        entry("edge-key", first.private_key_to_pem_pkcs8().unwrap()),
        entry(
            "second-cert",
            certificate(second, -60, 86_400).to_pem().unwrap(),
        ),
        entry("second-key", second.private_key_to_pem_pkcs8().unwrap()),
    ])
    .unwrap()
}

#[test]
fn a_later_listener_that_fails_leaves_no_cell_of_an_earlier_one() {
    let certs = ListenerCerts::default();
    let config = two_refs_config();
    let first = key();
    // The second listener's secrets are not in the bundle.
    let bundle = bundle(&first, -60, 86_400);
    let problem = match listener_tls_with(&config.listeners, &bundle, &certs) {
        Ok(_) => panic!("the second listener has no secrets"),
        Err(problem) => problem,
    };
    assert_eq!(problem.code, SECRET_MISSING);
    assert_eq!(problem.pointer, "/spec/listeners/1/tls/certificate_ref");
    assert!(
        certs.current("http").is_none() && certs.not_after().is_empty(),
        "the first listener's key must not stay in the registry"
    );
}

#[test]
fn committing_a_stage_forgets_the_cells_of_listeners_that_are_no_longer_configured() {
    let certs = ListenerCerts::default();
    let (first, second) = (key(), key());
    listener_tls_with(
        &two_refs_config().listeners,
        &two_bundle(&first, &second),
        &certs,
    )
    .unwrap();
    assert_eq!(certs.not_after().len(), 2);
    // The next configuration has the `http` listener only.
    let staged = certs
        .stage(&refs_config(), &bundle(&first, -60, 86_400))
        .unwrap()
        .replacing(&two_refs_config());
    assert_eq!(
        certs.not_after().len(),
        2,
        "nothing is forgotten before the commit"
    );
    staged.commit();
    assert!(certs.current("http").is_some());
    assert!(certs.current("second").is_none());
    assert_eq!(
        certs
            .not_after()
            .iter()
            .map(|(id, _)| id.as_str())
            .collect::<Vec<_>>(),
        ["http"]
    );
}

#[test]
fn the_cells_of_a_first_generation_are_forgotten_unless_it_is_kept() {
    let certs = ListenerCerts::default();
    let (first, second) = (key(), key());
    let config = two_refs_config();
    listener_tls_with(&config.listeners, &two_bundle(&first, &second), &certs).unwrap();
    {
        let _failed = certs.registered_for(&config.listeners);
    }
    assert!(
        certs.not_after().is_empty(),
        "a failed prepare leaves no cell"
    );

    listener_tls_with(&config.listeners, &two_bundle(&first, &second), &certs).unwrap();
    certs.registered_for(&config.listeners).keep();
    assert_eq!(certs.not_after().len(), 2);
}
