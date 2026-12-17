//! Startup loading of listener certificates and upstream CA bundles.

use std::path::Path;

use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_runtime::{Snapshot, TLS_INVALID, TLS_UNAVAILABLE, listener_tls};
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
