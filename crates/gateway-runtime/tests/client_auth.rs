//! A listener with `client_auth` (E2d): the real acceptor settings and the
//! real per-handshake hook, over an in-memory pipe. Every certificate is
//! built in memory and nothing touches the disk, except the trust-bundle
//! reload test, which writes a bundle file in a temporary directory.

use std::sync::Arc;
use std::sync::atomic::Ordering;

use gateway_config::ClientAuthMode;
use gateway_policy::{ClientCertEvidence, ClientCertReason};
use gateway_runtime::{CertCell, ClientAuthAccept, LeafMaterial, TrustBundle, TrustCell, harden};
use openssl::asn1::Asn1Time;
use openssl::ec::{EcGroup, EcKey};
use openssl::hash::{MessageDigest, hash};
use openssl::nid::Nid;
use openssl::pkey::{PKey, Private};
use openssl::ssl::{Ssl, SslAcceptor, SslContext, SslMethod, SslSession, SslSessionCacheMode};
use openssl::x509::extension::{
    BasicConstraints, ExtendedKeyUsage, KeyUsage, SubjectAlternativeName,
};
use openssl::x509::{X509, X509NameBuilder};
use pingora::protocols::tls::SslStream;
use pingora::protocols::tls::server::handshake_with_callback;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

struct Cert {
    x509: X509,
    key: PKey<Private>,
}

fn key() -> PKey<Private> {
    let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
    PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap()
}

/// A CA (self-signed, or an intermediate when `issuer` is given), or a client
/// leaf (`ca == false`) with the given SANs.
fn issue(name: &str, issuer: Option<&Cert>, ca: bool, uris: &[&str], dns: &[&str]) -> Cert {
    let key = key();
    let mut subject = X509NameBuilder::new().unwrap();
    subject.append_entry_by_text("CN", name).unwrap();
    let subject = subject.build();
    let mut b = X509::builder().unwrap();
    b.set_version(2).unwrap();
    b.set_subject_name(&subject).unwrap();
    b.set_pubkey(&key).unwrap();
    b.set_not_before(&Asn1Time::days_from_now(0).unwrap())
        .unwrap();
    b.set_not_after(&Asn1Time::days_from_now(30).unwrap())
        .unwrap();
    if ca {
        b.append_extension(BasicConstraints::new().critical().ca().build().unwrap())
            .unwrap();
        b.append_extension(
            KeyUsage::new()
                .critical()
                .key_cert_sign()
                .crl_sign()
                .build()
                .unwrap(),
        )
        .unwrap();
    } else {
        b.append_extension(ExtendedKeyUsage::new().client_auth().build().unwrap())
            .unwrap();
    }
    if !uris.is_empty() || !dns.is_empty() {
        let mut san = SubjectAlternativeName::new();
        uris.iter().for_each(|u| {
            san.uri(u);
        });
        dns.iter().for_each(|d| {
            san.dns(d);
        });
        let ctx = b.x509v3_context(issuer.map(|i| &*i.x509), None);
        let ext = san.build(&ctx).unwrap();
        b.append_extension(ext).unwrap();
    }
    match issuer {
        Some(parent) => {
            b.set_issuer_name(parent.x509.subject_name()).unwrap();
            b.sign(&parent.key, MessageDigest::sha256()).unwrap();
        }
        None => {
            b.set_issuer_name(&subject).unwrap();
            b.sign(&key, MessageDigest::sha256()).unwrap();
        }
    }
    Cert {
        x509: b.build(),
        key,
    }
}

fn trust(cas: &[&Cert]) -> TrustBundle {
    let pem: Vec<u8> = cas.iter().flat_map(|c| c.x509.to_pem().unwrap()).collect();
    TrustBundle::from_pem(&pem, "/spec/listeners/0/client_auth/ca_file", "the CA file").unwrap()
}

/// The listener's own certificate, as a cell.
fn server_cell() -> Arc<CertCell> {
    let ca = issue("server-ca", None, true, &[], &[]);
    let server = issue("server.test", Some(&ca), false, &[], &["server.test"]);
    let material = LeafMaterial::from_pems(
        &server.x509.to_pem().unwrap(),
        &server.key.private_key_to_pem_pkcs8().unwrap(),
        "/c",
        "/k",
        "the certificate secret",
        "the private key secret",
    )
    .unwrap();
    Arc::new(CertCell::new(material))
}

fn acceptor(mode: ClientAuthMode, depth: u8) -> SslAcceptor {
    let mut builder = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls()).unwrap();
    harden(&mut builder, mode, depth).unwrap();
    builder.build()
}

fn client_context(chain: Option<(&Cert, &[&Cert])>) -> SslContext {
    let mut b = SslContext::builder(SslMethod::tls()).unwrap();
    b.set_session_cache_mode(SslSessionCacheMode::CLIENT);
    if let Some((cert, extra)) = chain {
        b.set_certificate(&cert.x509).unwrap();
        b.set_private_key(&cert.key).unwrap();
        for e in extra {
            b.add_extra_chain_cert(e.x509.clone()).unwrap();
        }
    }
    b.build()
}

struct Outcome {
    accepted: bool,
    evidence: Option<ClientCertEvidence>,
    resumed: bool,
    session: Option<SslSession>,
}

async fn handshake(
    acceptor: &SslAcceptor,
    accept: &ClientAuthAccept,
    context: &SslContext,
    session: Option<&SslSession>,
) -> Outcome {
    let (client, server) = tokio::io::duplex(64 * 1024);
    let mut ssl = Ssl::new(context).unwrap();
    if let Some(session) = session {
        // SAFETY: the session comes from a context with the same settings.
        unsafe { ssl.set_session(session).unwrap() };
    }
    let task = tokio::spawn(async move {
        let mut stream = SslStream::new(ssl, client).unwrap();
        if stream.connect().await.is_err() {
            return None;
        }
        let mut one = [0_u8; 1];
        let _ = stream.read_exact(&mut one).await;
        let ticket = stream.ssl().session().map(|s| s.to_owned());
        let _ = stream.shutdown().await;
        ticket
    });
    let mut outcome = Outcome {
        accepted: false,
        evidence: None,
        resumed: false,
        session: None,
    };
    if let Ok(mut stream) = handshake_with_callback(acceptor, server, accept).await {
        outcome.accepted = true;
        outcome.resumed = stream.ssl().session_reused();
        outcome.evidence = stream
            .ssl_digest()
            .and_then(|d| d.extension.get::<ClientCertEvidence>().cloned());
        let _ = stream.write_all(b"x").await;
        let _ = stream.flush().await;
        outcome.session = task.await.unwrap();
        let _ = stream.shutdown().await;
    } else {
        let _ = task.await;
    }
    outcome
}

fn listener(cell: Arc<TrustCell>) -> ClientAuthAccept {
    ClientAuthAccept::new(cell, Some(server_cell()))
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

#[tokio::test]
async fn a_verified_certificate_is_read_into_fingerprints_and_names() {
    let ca = issue("client-ca", None, true, &[], &[]);
    let client = issue(
        "orders",
        Some(&ca),
        false,
        &["spiffe://acme/orders"],
        &["Orders.Acme.Test"],
    );
    let cell = Arc::new(TrustCell::new(trust(&[&ca])));
    let outcome = handshake(
        &acceptor(ClientAuthMode::Optional, 3),
        &listener(Arc::clone(&cell)),
        &client_context(Some((&client, &[]))),
        None,
    )
    .await;
    assert!(outcome.accepted);
    let Some(ClientCertEvidence::Verified(info)) = outcome.evidence else {
        panic!("no verified evidence");
    };
    let der = client.x509.to_der().unwrap();
    assert_eq!(
        info.cert_sha256,
        hex(&hash(MessageDigest::sha256(), &der).unwrap())
    );
    let spki = client.key.public_key_to_der().unwrap();
    assert_eq!(
        info.spki_sha256,
        hex(&hash(MessageDigest::sha256(), &spki).unwrap())
    );
    assert_eq!(info.san_uris, ["spiffe://acme/orders"]);
    assert_eq!(
        info.san_dns,
        ["orders.acme.test"],
        "DNS names are lower-cased"
    );
    assert!(info.not_after_unix > 0);
    assert!(info.trust.is_current());
}

#[tokio::test]
async fn without_a_certificate_optional_mode_has_no_evidence_and_required_mode_refuses() {
    let ca = issue("client-ca", None, true, &[], &[]);
    let cell = Arc::new(TrustCell::new(trust(&[&ca])));
    let none = client_context(None);
    let optional = handshake(
        &acceptor(ClientAuthMode::Optional, 3),
        &listener(Arc::clone(&cell)),
        &none,
        None,
    )
    .await;
    assert!(optional.accepted);
    assert_eq!(optional.evidence, None);
    let required = handshake(
        &acceptor(ClientAuthMode::Required, 3),
        &listener(cell),
        &none,
        None,
    )
    .await;
    assert!(!required.accepted);
}

#[tokio::test]
async fn a_certificate_from_another_ca_never_reaches_the_request_path() {
    let (ca, other) = (
        issue("client-ca", None, true, &[], &[]),
        issue("other-ca", None, true, &[], &[]),
    );
    let stranger = issue("stranger", Some(&other), false, &[], &[]);
    let cell = Arc::new(TrustCell::new(trust(&[&ca])));
    for mode in [ClientAuthMode::Optional, ClientAuthMode::Required] {
        let outcome = handshake(
            &acceptor(mode, 3),
            &listener(Arc::clone(&cell)),
            &client_context(Some((&stranger, &[]))),
            None,
        )
        .await;
        assert!(!outcome.accepted, "{mode:?}");
    }
}

#[tokio::test]
async fn more_than_sixteen_names_of_a_kind_is_malformed() {
    let ca = issue("client-ca", None, true, &[], &[]);
    let names: Vec<String> = (0..17).map(|i| format!("n{i}.acme.test")).collect();
    let refs: Vec<&str> = names.iter().map(String::as_str).collect();
    let crowded = issue("crowded", Some(&ca), false, &[], &refs);
    let sixteen = issue("sixteen", Some(&ca), false, &[], &refs[..16]);
    let cell = Arc::new(TrustCell::new(trust(&[&ca])));
    let acceptor = acceptor(ClientAuthMode::Optional, 3);
    let one = handshake(
        &acceptor,
        &listener(Arc::clone(&cell)),
        &client_context(Some((&crowded, &[]))),
        None,
    )
    .await;
    assert_eq!(
        one.evidence,
        Some(ClientCertEvidence::Refused(ClientCertReason::Malformed))
    );
    let two = handshake(
        &acceptor,
        &listener(cell),
        &client_context(Some((&sixteen, &[]))),
        None,
    )
    .await;
    assert!(matches!(
        two.evidence,
        Some(ClientCertEvidence::Verified(_))
    ));
}

#[tokio::test]
async fn the_chain_depth_counts_intermediates() {
    let root = issue("root", None, true, &[], &[]);
    let mid1 = issue("mid1", Some(&root), true, &[], &[]);
    let mid2 = issue("mid2", Some(&mid1), true, &[], &[]);
    let client = issue("deep", Some(&mid2), false, &[], &[]);
    let cell = Arc::new(TrustCell::new(trust(&[&root])));
    let context = client_context(Some((&client, &[&mid2, &mid1])));
    for (depth, accepted) in [(1_u8, false), (2, true), (3, true)] {
        let outcome = handshake(
            &acceptor(ClientAuthMode::Required, depth),
            &listener(Arc::clone(&cell)),
            &context,
            None,
        )
        .await;
        assert_eq!(outcome.accepted, accepted, "depth {depth}");
    }
}

#[tokio::test]
async fn adding_a_ca_keeps_connections_and_removing_one_ends_them() {
    let (ca1, ca2) = (
        issue("ca-one", None, true, &[], &[]),
        issue("ca-two", None, true, &[], &[]),
    );
    let one = issue("one", Some(&ca1), false, &[], &[]);
    let two = issue("two", Some(&ca2), false, &[], &[]);
    let cell = Arc::new(TrustCell::new(trust(&[&ca1])));
    let acceptor = acceptor(ClientAuthMode::Optional, 3);
    let accept = listener(Arc::clone(&cell));
    let first = handshake(&acceptor, &accept, &client_context(Some((&one, &[]))), None).await;
    let Some(ClientCertEvidence::Verified(info)) = first.evidence else {
        panic!("verified");
    };
    assert_eq!(info.trust.verified_under, 1);

    // A rotation overlap: the new CA is added. The first connection stays valid and
    // the next handshake of the new CA's client is accepted.
    cell.replace(trust(&[&ca1, &ca2]));
    assert!(info.trust.is_current());
    assert!(
        handshake(&acceptor, &accept, &client_context(Some((&two, &[]))), None)
            .await
            .accepted
    );

    // The old CA is removed: the connection verified under it is stale, and
    // its client is refused at the next handshake.
    cell.replace(trust(&[&ca2]));
    assert!(!info.trust.is_current());
    assert_eq!(cell.generation(), 2);
    assert!(
        !handshake(&acceptor, &accept, &client_context(Some((&one, &[]))), None)
            .await
            .accepted
    );

    // The same bundle again changes nothing.
    cell.replace(trust(&[&ca2]));
    assert_eq!(cell.generation(), 2);
    assert_eq!(info.trust.current.load(Ordering::Acquire), 2);
}

#[tokio::test]
async fn a_session_is_never_resumed() {
    let ca = issue("client-ca", None, true, &[], &[]);
    let client = issue("orders", Some(&ca), false, &[], &[]);
    let cell = Arc::new(TrustCell::new(trust(&[&ca])));
    let acceptor = acceptor(ClientAuthMode::Optional, 3);
    let accept = listener(cell);
    let context = client_context(Some((&client, &[])));
    let first = handshake(&acceptor, &accept, &context, None).await;
    assert!(first.accepted && !first.resumed);
    // TLS 1.3 hands out no ticket at all; if a client held one anyway, it is
    // refused: the second handshake is a full one.
    if let Some(session) = &first.session {
        let second = handshake(&acceptor, &accept, &context, Some(session)).await;
        assert!(second.accepted && !second.resumed);
    }
}

/// The rules of a `client_cert` policy with one DNS row, written in lower case.
fn dns_rule() -> gateway_policy::ClientCertRules {
    let policy: gateway_config::ClientCertPolicy = serde_json::from_value(serde_json::json!({
        "id": "certs",
        "mappings": [{ "san_dns": "orders.acme.test", "consumer": "orders" }]
    }))
    .unwrap();
    gateway_policy::ClientCertRules::from_config(&policy)
}

/// What a client certificate with this one DNS name maps to under `dns_rule`.
async fn mapped(name: &str) -> Result<String, ClientCertReason> {
    let ca = issue("client-ca", None, true, &[], &[]);
    let client = issue("orders", Some(&ca), false, &[], &[name]);
    let cell = Arc::new(TrustCell::new(trust(&[&ca])));
    let outcome = handshake(
        &acceptor(ClientAuthMode::Optional, 3),
        &listener(cell),
        &client_context(Some((&client, &[]))),
        None,
    )
    .await;
    assert!(outcome.accepted, "{name}");
    let identity = dns_rule().authenticate("certs", outcome.evidence.as_ref(), 0)?;
    Ok(identity.consumer.as_deref().unwrap().to_string())
}

#[tokio::test]
async fn an_upper_case_or_dotted_dns_name_maps_to_the_rule_written_in_lower_case() {
    for name in [
        "orders.acme.test",
        "Orders.ACME.Test",
        "ORDERS.ACME.TEST",
        "orders.acme.test.",
        "Orders.Acme.Test.",
    ] {
        assert_eq!(
            mapped(name).await.as_deref(),
            Ok("client_cert:orders"),
            "{name}"
        );
    }
}

#[tokio::test]
async fn only_one_trailing_dot_is_dropped_from_a_dns_name() {
    assert_eq!(
        mapped("orders.acme.test..").await,
        Err(ClientCertReason::Unmapped)
    );
    assert_eq!(
        mapped("orders.acme.test.example").await,
        Err(ClientCertReason::Unmapped)
    );
}

mod registry {
    use super::*;
    use gateway_config::{
        CompileContext, CompiledConfig, SecretBundle, compile_config, parse_config,
    };
    use gateway_runtime::{ListenerCerts, TLS_UNAVAILABLE, listener_tls_with};
    use serde_json::{Value, json};

    fn config(dir: &std::path::Path, ca_file: &str) -> CompiledConfig {
        let path = format!(
            "{}/../../examples/standalone/gateway-minimal.json",
            env!("CARGO_MANIFEST_DIR")
        );
        let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
        doc["spec"]["listeners"][0]["tls"] = json!({
            "certificate_file": dir.join("server.pem").to_str().unwrap(),
            "private_key_file": dir.join("server.key").to_str().unwrap()
        });
        doc["spec"]["listeners"][0]["client_auth"] = json!({ "ca_file": ca_file });
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    fn setup(test: &str) -> (std::path::PathBuf, String) {
        let dir =
            std::env::temp_dir().join(format!("gw-client-auth-{}-{test}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let ca = issue("server-ca", None, true, &[], &[]);
        let server = issue("api.localhost", Some(&ca), false, &[], &[]);
        let mut chain = server.x509.to_pem().unwrap();
        chain.extend(ca.x509.to_pem().unwrap());
        std::fs::write(dir.join("server.pem"), chain).unwrap();
        std::fs::write(
            dir.join("server.key"),
            server.key.private_key_to_pem_pkcs8().unwrap(),
        )
        .unwrap();
        let ca_file = dir.join("clients.pem");
        (dir, ca_file.to_str().unwrap().to_string())
    }

    fn write_cas(path: &str, cas: &[&Cert]) {
        let pem: Vec<u8> = cas.iter().flat_map(|c| c.x509.to_pem().unwrap()).collect();
        std::fs::write(path, pem).unwrap();
    }

    #[test]
    fn a_reload_reads_the_bundle_again_and_a_removed_ca_counts_up_the_generation() {
        let (dir, ca_file) = setup("reload");
        let (ca1, ca2) = (
            issue("ca-one", None, true, &[], &[]),
            issue("ca-two", None, true, &[], &[]),
        );
        write_cas(&ca_file, &[&ca1]);
        let config = config(&dir, &ca_file);
        let certs = ListenerCerts::default();
        listener_tls_with(&config.listeners, &SecretBundle::empty(), &certs).unwrap();
        let cell = certs.trust_cell("http").expect("a trust cell");
        assert_eq!(cell.generation(), 1);
        assert_eq!(certs.trust_status()[0].1, 1);

        // An added CA: the new bundle applies, the generation stays.
        write_cas(&ca_file, &[&ca1, &ca2]);
        certs
            .stage(&config, &SecretBundle::empty())
            .unwrap()
            .commit();
        assert_eq!((cell.current().len(), cell.generation()), (2, 1));

        // A removed CA: the generation counts up.
        write_cas(&ca_file, &[&ca2]);
        certs
            .stage(&config, &SecretBundle::empty())
            .unwrap()
            .commit();
        assert_eq!((cell.current().len(), cell.generation()), (1, 2));

        // A file that cannot be used is a problem and changes nothing.
        std::fs::write(&ca_file, b"not a certificate").unwrap();
        let problems = certs.stage(&config, &SecretBundle::empty()).unwrap_err();
        assert_eq!(problems[0].code, gateway_runtime::TLS_INVALID);
        assert_eq!(problems[0].pointer, "/spec/listeners/0/client_auth/ca_file");
        assert!(!problems[0].message.contains("not a certificate"));
        std::fs::remove_file(&ca_file).unwrap();
        let problems = certs.stage(&config, &SecretBundle::empty()).unwrap_err();
        assert_eq!(problems[0].code, TLS_UNAVAILABLE);
        assert_eq!((cell.current().len(), cell.generation()), (1, 2));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_bundle_that_is_unreadable_at_startup_stops_the_first_generation() {
        let (dir, ca_file) = setup("startup");
        let config = config(&dir, &ca_file);
        let certs = ListenerCerts::default();
        let problem = listener_tls_with(&config.listeners, &SecretBundle::empty(), &certs)
            .err()
            .expect("no CA file, no listener");
        assert_eq!(problem.code, TLS_UNAVAILABLE);
        assert!(certs.trust_cell("http").is_none());
        std::fs::remove_dir_all(dir).unwrap();
    }
}
