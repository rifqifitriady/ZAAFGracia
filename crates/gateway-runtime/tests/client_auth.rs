//! A listener with `client_auth`: the real acceptor settings and the
//! real per-handshake hook, over an in-memory pipe. Every certificate is
//! built in memory and nothing touches the disk, except the trust-bundle
//! reload test, which writes a bundle file in a temporary directory.

use std::sync::Arc;
use std::sync::atomic::Ordering;

use async_trait::async_trait;
use gateway_config::ClientAuthMode;
use gateway_policy::{ClientCertEvidence, ClientCertReason};
use gateway_runtime::{CertCell, ClientAuthAccept, LeafMaterial, TrustBundle, TrustCell, harden};
use openssl::asn1::Asn1Time;
use openssl::ec::{EcGroup, EcKey};
use openssl::hash::{MessageDigest, hash};
use openssl::nid::Nid;
use openssl::pkey::{PKey, Private};
use openssl::rsa::Rsa;
use openssl::ssl::{
    Ssl, SslAcceptor, SslAcceptorBuilder, SslContext, SslMethod, SslSession, SslSessionCacheMode,
    SslVerifyMode, SslVersion,
};
use openssl::symm::Cipher;
use openssl::x509::extension::{
    BasicConstraints, ExtendedKeyUsage, KeyUsage, SubjectAlternativeName,
};
use openssl::x509::store::{X509Store, X509StoreBuilder};
use openssl::x509::{X509, X509NameBuilder};
use pingora::listeners::TlsAccept;
use pingora::protocols::tls::server::handshake_with_callback;
use pingora::protocols::tls::{SslStream, TlsRef};
use pingora::tls::ext;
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
    client_context_up_to(chain, None)
}

/// The same, speaking no version above `max` (TLS 1.2 when `Some(TLS1_2)`).
fn client_context_up_to(chain: Option<(&Cert, &[&Cert])>, max: Option<SslVersion>) -> SslContext {
    let mut b = SslContext::builder(SslMethod::tls()).unwrap();
    b.set_session_cache_mode(SslSessionCacheMode::CLIENT);
    b.set_max_proto_version(max).unwrap();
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
    accept: &(dyn TlsAccept + Send + Sync),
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

/// An acceptor that holds its own server certificate (the shape of a listener
/// with `tls.*_file`), as `mozilla_intermediate_v5` builds it, and `adjust`
/// applied before it is built.
fn acceptor_with_certificate(adjust: impl FnOnce(&mut SslAcceptorBuilder)) -> SslAcceptor {
    let ca = issue("server-ca", None, true, &[], &[]);
    let server = issue("server.test", Some(&ca), false, &[], &["server.test"]);
    let mut builder = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls()).unwrap();
    builder.set_certificate(&server.x509).unwrap();
    builder.set_private_key(&server.key).unwrap();
    adjust(&mut builder);
    builder.build()
}

const BOTH_VERSIONS: [(&str, Option<SslVersion>); 2] =
    [("TLS 1.2", Some(SslVersion::TLS1_2)), ("TLS 1.3", None)];

#[tokio::test]
async fn a_session_is_never_resumed_under_either_version() {
    let ca = issue("client-ca", None, true, &[], &[]);
    let client = issue("orders", Some(&ca), false, &[], &[]);
    for (label, max) in BOTH_VERSIONS {
        let cell = Arc::new(TrustCell::new(trust(&[&ca])));
        let acceptor = acceptor(ClientAuthMode::Optional, 3);
        let accept = listener(cell);
        let context = client_context_up_to(Some((&client, &[])), max);
        let first = handshake(&acceptor, &accept, &context, None).await;
        assert!(first.accepted && !first.resumed, "{label}");
        // The client holds a session to offer, so the second handshake really
        // is an attempt to resume it.
        let session = first
            .session
            .unwrap_or_else(|| panic!("{label}: the client holds no session"));
        let second = handshake(&acceptor, &accept, &context, Some(&session)).await;
        assert!(second.accepted, "{label}");
        assert!(!second.resumed, "{label}: the session was resumed");
        // A full handshake, verified against the bundle of now.
        assert!(
            matches!(second.evidence, Some(ClientCertEvidence::Verified(_))),
            "{label}: {:?}",
            second.evidence
        );
    }
}

/// The control of the test above, and the backstop of the hardening: with
/// client verification but none of the three resumption settings, the same
/// client session is resumed under both versions, OpenSSL then skips the
/// certificate callback, no stamp is set and the evidence is refused.
#[tokio::test]
async fn a_resumed_session_carries_no_stamp_and_is_refused() {
    let ca = issue("client-ca", None, true, &[], &[]);
    let client = issue("orders", Some(&ca), false, &[], &[]);
    for (label, max) in BOTH_VERSIONS {
        let acceptor = acceptor_with_certificate(|b| {
            b.set_verify(SslVerifyMode::PEER);
            b.set_session_id_context(b"unhardened").unwrap();
        });
        let accept = ClientAuthAccept::new(Arc::new(TrustCell::new(trust(&[&ca]))), None);
        let context = client_context_up_to(Some((&client, &[])), max);
        let first = handshake(&acceptor, &accept, &context, None).await;
        assert!(
            matches!(first.evidence, Some(ClientCertEvidence::Verified(_))),
            "{label}"
        );
        let session = first
            .session
            .unwrap_or_else(|| panic!("{label}: the client holds no session"));
        let second = handshake(&acceptor, &accept, &context, Some(&session)).await;
        assert!(second.accepted && second.resumed, "{label}");
        assert_eq!(
            second.evidence,
            Some(ClientCertEvidence::Refused(ClientCertReason::Untrusted)),
            "{label}"
        );
    }
}

/// A hook that sets the verify store like the real certificate callback but
/// never stamps the connection, and leaves the completion to the real hook.
struct NoStamp {
    inner: ClientAuthAccept,
    store: X509Store,
}

#[async_trait]
impl TlsAccept for NoStamp {
    async fn certificate_callback(&self, ssl: &mut TlsRef) {
        ext::ssl_set_verify_cert_store(ssl, &self.store).unwrap();
    }

    async fn handshake_complete_callback(
        &self,
        ssl: &TlsRef,
    ) -> Option<Arc<dyn std::any::Any + Send + Sync>> {
        self.inner.handshake_complete_callback(ssl).await
    }
}

#[tokio::test]
async fn a_peer_that_verifies_but_carries_no_stamp_is_refused() {
    let ca = issue("client-ca", None, true, &[], &[]);
    let client = issue("orders", Some(&ca), false, &[], &[]);
    let mut store = X509StoreBuilder::new().unwrap();
    store.add_cert(ca.x509.clone()).unwrap();
    let hook = NoStamp {
        inner: ClientAuthAccept::new(Arc::new(TrustCell::new(trust(&[&ca]))), None),
        store: store.build(),
    };
    let acceptor = acceptor_with_certificate(|b| harden(b, ClientAuthMode::Optional, 3).unwrap());
    let outcome = handshake(
        &acceptor,
        &hook,
        &client_context(Some((&client, &[]))),
        None,
    )
    .await;
    // The chain verified and the handshake completed: only the missing stamp
    // keeps the certificate from the request path.
    assert!(outcome.accepted);
    assert_eq!(
        outcome.evidence,
        Some(ClientCertEvidence::Refused(ClientCertReason::Untrusted))
    );
}

#[tokio::test]
async fn a_failed_verification_that_a_callback_overrode_is_refused() {
    let (ca, other) = (
        issue("client-ca", None, true, &[], &[]),
        issue("other-ca", None, true, &[], &[]),
    );
    let stranger = issue("stranger", Some(&other), false, &[], &[]);
    // A verify callback that waves every failure through: the handshake
    // completes with a certificate that did not verify.
    let acceptor = acceptor_with_certificate(|b| {
        harden(b, ClientAuthMode::Optional, 3).unwrap();
        b.set_verify_callback(SslVerifyMode::PEER, |_, _| true);
    });
    let accept = ClientAuthAccept::new(Arc::new(TrustCell::new(trust(&[&ca]))), None);
    let outcome = handshake(
        &acceptor,
        &accept,
        &client_context(Some((&stranger, &[]))),
        None,
    )
    .await;
    assert!(outcome.accepted);
    assert_eq!(
        outcome.evidence,
        Some(ClientCertEvidence::Refused(ClientCertReason::Untrusted))
    );
}

/// Every kind of private-key block PEM has, generated here and never kept.
fn private_key_blocks() -> Vec<(&'static str, Vec<u8>)> {
    let ec = EcKey::generate(&EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap()).unwrap();
    let rsa = Rsa::generate(2048).unwrap();
    let pkcs8 = PKey::from_ec_key(ec.clone()).unwrap();
    vec![
        ("PRIVATE KEY", pkcs8.private_key_to_pem_pkcs8().unwrap()),
        ("RSA PRIVATE KEY", rsa.private_key_to_pem().unwrap()),
        ("EC PRIVATE KEY", ec.private_key_to_pem().unwrap()),
        (
            "ENCRYPTED PRIVATE KEY",
            pkcs8
                .private_key_to_pem_pkcs8_passphrase(Cipher::aes_256_cbc(), b"not-a-secret")
                .unwrap(),
        ),
    ]
}

#[test]
fn a_bundle_that_also_holds_a_private_key_is_refused_without_echoing_it() {
    let ca = issue("client-ca", None, true, &[], &[]);
    let ca_pem = ca.x509.to_pem().unwrap();
    for (label, key) in private_key_blocks() {
        let text = String::from_utf8(key.clone()).unwrap();
        assert!(
            text.contains(&format!("-----BEGIN {label}-----")),
            "{label}"
        );
        let body: &str = text.lines().nth(1).unwrap();
        // The key after the certificate, before it, and alone.
        let after = [ca_pem.clone(), key.clone()].concat();
        let before = [key.clone(), ca_pem.clone()].concat();
        let between = [ca_pem.clone(), key.clone(), ca_pem.clone()].concat();
        for (place, pem) in [
            ("after", after),
            ("before", before),
            ("between", between),
            ("alone", key.clone()),
        ] {
            let problem = TrustBundle::from_pem(&pem, "/spec/x/ca_ref", "the CA secret")
                .expect_err(&format!("{label} {place}"));
            assert_eq!(
                problem.code,
                gateway_runtime::TLS_INVALID,
                "{label} {place}"
            );
            assert_eq!(problem.pointer, "/spec/x/ca_ref", "{label} {place}");
            assert_eq!(
                problem.message, "the CA secret holds key material",
                "{label} {place}"
            );
            assert!(!problem.message.contains(body), "{label} {place}");
        }
    }
}

#[test]
fn a_bundle_of_certificates_alone_is_still_accepted() {
    let (one, two) = (
        issue("ca-one", None, true, &[], &[]),
        issue("ca-two", None, true, &[], &[]),
    );
    assert_eq!(trust(&[&one, &two]).len(), 2);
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
    use openssl::ssl::SslOptions;
    use pingora::listeners::tls::TlsSettings;
    use serde_json::{Value, json};

    /// The minimal document with its one listener on HTTPS, `tls` as given
    /// and `client_auth` when there is one.
    fn compiled(tls: Value, client_auth: Option<Value>) -> CompiledConfig {
        let path = format!(
            "{}/../../examples/standalone/gateway-minimal.json",
            env!("CARGO_MANIFEST_DIR")
        );
        let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
        doc["spec"]["listeners"][0]["tls"] = tls;
        if let Some(client_auth) = client_auth {
            doc["spec"]["listeners"][0]["client_auth"] = client_auth;
        }
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    fn config(dir: &std::path::Path, ca_file: &str) -> CompiledConfig {
        compiled(
            json!({
                "certificate_file": dir.join("server.pem").to_str().unwrap(),
                "private_key_file": dir.join("server.key").to_str().unwrap()
            }),
            Some(json!({ "ca_file": ca_file })),
        )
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

    fn secret(id: &str, pem: Vec<u8>) -> gateway_config::SecretEntry {
        gateway_config::SecretEntry {
            id: id.into(),
            version: "1".into(),
            media_type: "application/x-pem-file".into(),
            sha256: openssl::sha::sha256(&pem),
            value: gateway_config::Secret::new(pem),
        }
    }

    /// Whether the acceptor settings carry what `harden` sets that can be
    /// read back: no tickets, and the session cache off (the setter returns
    /// the mode that was set before).
    fn never_resumes(settings: &mut TlsSettings) -> bool {
        let no_ticket = settings.options().contains(SslOptions::NO_TICKET);
        let cache_was_off =
            settings.set_session_cache_mode(SslSessionCacheMode::OFF) == SslSessionCacheMode::OFF;
        no_ticket && cache_was_off
    }

    /// Whether the acceptor settings refuse a renegotiation, so the
    /// certificate verified at the handshake stays the one the connection has.
    fn refuses_renegotiation(settings: &TlsSettings) -> bool {
        settings.options().contains(SslOptions::NO_RENEGOTIATION)
    }

    /// The settings of the one listener of `config`.
    fn built(config: &CompiledConfig, bundle: &SecretBundle, certs: &ListenerCerts) -> TlsSettings {
        listener_tls_with(&config.listeners, bundle, certs)
            .unwrap()
            .remove(0)
            .expect("an HTTPS listener has settings")
    }

    #[test]
    fn a_file_listener_with_client_auth_gets_the_hardened_acceptor() {
        let (dir, ca_file) = setup("wiring-file");
        write_cas(&ca_file, &[&issue("ca-one", None, true, &[], &[])]);
        let certs = ListenerCerts::default();
        let mut settings = built(&config(&dir, &ca_file), &SecretBundle::empty(), &certs);
        assert!(never_resumes(&mut settings));
        assert!(refuses_renegotiation(&settings));
        assert!(certs.trust_cell("http").is_some());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_reference_listener_with_client_auth_gets_the_hardened_acceptor() {
        let ca = issue("server-ca", None, true, &[], &[]);
        let server = issue("api.localhost", Some(&ca), false, &[], &[]);
        let bundle = SecretBundle::from_entries(vec![
            secret("edge-cert", server.x509.to_pem().unwrap()),
            secret("edge-key", server.key.private_key_to_pem_pkcs8().unwrap()),
            secret(
                "client-ca",
                issue("ca-one", None, true, &[], &[]).x509.to_pem().unwrap(),
            ),
        ])
        .unwrap();
        let config = compiled(
            json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" }),
            Some(json!({ "ca_ref": "client-ca" })),
        );
        let certs = ListenerCerts::default();
        let mut settings = built(&config, &bundle, &certs);
        assert!(never_resumes(&mut settings));
        assert!(refuses_renegotiation(&settings));
        assert!(certs.trust_cell("http").is_some());
    }

    #[test]
    fn a_listener_without_client_auth_keeps_the_default_acceptor() {
        let (dir, _) = setup("wiring-plain");
        let certs = ListenerCerts::default();
        let config = compiled(
            json!({
                "certificate_file": dir.join("server.pem").to_str().unwrap(),
                "private_key_file": dir.join("server.key").to_str().unwrap()
            }),
            None,
        );
        let mut settings = built(&config, &SecretBundle::empty(), &certs);
        assert!(!never_resumes(&mut settings));
        assert!(!refuses_renegotiation(&settings));
        assert!(certs.trust_cell("http").is_none());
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
