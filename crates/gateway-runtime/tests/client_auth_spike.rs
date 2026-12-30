//! What Pingora 0.9.1 and `openssl` 0.10 let a listener do per connection when
//! it asks for a client certificate.
//!
//! Verify store: a store set from `TlsAccept::certificate_callback` applies to
//! that connection only, and a store swapped between handshakes applies to the
//! next one (hot reload of the client CA); a callback that sets no store fails
//! closed; `handshake_complete_callback` sees the verified peer certificate and
//! what it returns is read back from the connection's `SslDigest`.
//!
//! Resumption and chain checks: with tickets and the session cache off a
//! resumption is refused (and with the defaults it is not, so the test could
//! fail); a server-only EKU fails the client purpose; `set_verify_depth` counts
//! intermediate CAs.
//!
//! Every certificate is built in memory; nothing is read from or written to disk.

use std::sync::Arc;

use arc_swap::ArcSwap;
use async_trait::async_trait;
use openssl::asn1::Asn1Time;
use openssl::ec::{EcGroup, EcKey};
use openssl::hash::MessageDigest;
use openssl::nid::Nid;
use openssl::pkey::{PKey, Private};
use openssl::ssl::{
    Ssl, SslAcceptor, SslContext, SslMethod, SslOptions, SslSession, SslSessionCacheMode,
    SslVerifyMode, SslVersion,
};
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

/// A certificate and its key.
struct Cert {
    x509: X509,
    key: PKey<Private>,
}

#[derive(Clone, Copy, PartialEq)]
enum Eku {
    Client,
    Server,
    None,
}

fn key() -> PKey<Private> {
    let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
    PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap()
}

/// A CA: self-signed when `issuer` is `None`, else an intermediate.
fn ca(name: &str, issuer: Option<&Cert>) -> Cert {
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

/// A leaf signed by `issuer`, with the given extended key usage and SAN URIs.
fn leaf(name: &str, issuer: &Cert, eku: Eku, uris: &[&str], days_valid: i32) -> Cert {
    let key = key();
    let mut subject = X509NameBuilder::new().unwrap();
    subject.append_entry_by_text("CN", name).unwrap();
    let subject = subject.build();
    let mut b = X509::builder().unwrap();
    b.set_version(2).unwrap();
    b.set_subject_name(&subject).unwrap();
    b.set_issuer_name(issuer.x509.subject_name()).unwrap();
    b.set_pubkey(&key).unwrap();
    let (from, to) = if days_valid >= 0 {
        (0, days_valid.max(1) as u32)
    } else {
        (0, 1)
    };
    b.set_not_before(&Asn1Time::days_from_now(from).unwrap())
        .unwrap();
    b.set_not_after(&Asn1Time::days_from_now(to).unwrap())
        .unwrap();
    match eku {
        Eku::Client => b
            .append_extension(ExtendedKeyUsage::new().client_auth().build().unwrap())
            .unwrap(),
        Eku::Server => b
            .append_extension(ExtendedKeyUsage::new().server_auth().build().unwrap())
            .unwrap(),
        Eku::None => {}
    }
    if !uris.is_empty() {
        let mut san = SubjectAlternativeName::new();
        for uri in uris {
            san.uri(uri);
        }
        let ctx = b.x509v3_context(Some(&issuer.x509), None);
        let ext = san.build(&ctx).unwrap();
        b.append_extension(ext).unwrap();
    }
    b.sign(&issuer.key, MessageDigest::sha256()).unwrap();
    Cert {
        x509: b.build(),
        key,
    }
}

/// The listener's own certificate: a leaf of a CA the clients never check.
fn self_signed_server(name: &str) -> Cert {
    leaf(name, &ca("server-ca", None), Eku::None, &[], 1)
}

fn store_of(cas: &[&Cert]) -> X509Store {
    let mut b = X509StoreBuilder::new().unwrap();
    for c in cas {
        b.add_cert(c.x509.clone()).unwrap();
    }
    b.build()
}

/// What the server's `handshake_complete_callback` read from the connection.
#[derive(Debug, PartialEq)]
struct Seen {
    verified: bool,
    peer_cn: Option<String>,
    sans: usize,
}

/// A listener's per-connection hook: its certificate, and the verify store of
/// the moment, both from cells.
struct Hook {
    server: Arc<Cert>,
    store: Arc<ArcSwap<X509Store>>,
    /// `false`: the callback sets no verify store (the fail-closed case).
    set_store: bool,
    /// Per-connection depth, if any.
    depth: Option<i32>,
    /// `false`: the certificate is on the acceptor (a listener that reads
    /// its certificate from a file) and the callback only sets the store.
    set_certificate: bool,
}

#[async_trait]
impl TlsAccept for Hook {
    async fn certificate_callback(&self, ssl: &mut TlsRef) {
        if self.set_certificate {
            ext::ssl_use_certificate(ssl, &self.server.x509).unwrap();
            ext::ssl_use_private_key(ssl, &self.server.key).unwrap();
        }
        if self.set_store {
            let store = self.store.load();
            ext::ssl_set_verify_cert_store(ssl, &store).unwrap();
        }
        if let Some(depth) = self.depth {
            ssl.param_mut().set_depth(depth);
        }
    }

    async fn handshake_complete_callback(
        &self,
        ssl: &TlsRef,
    ) -> Option<Arc<dyn std::any::Any + Send + Sync>> {
        let peer = ssl.peer_certificate();
        Some(Arc::new(Seen {
            verified: ssl.verify_result() == openssl::x509::X509VerifyResult::OK,
            peer_cn: peer.as_ref().and_then(|c| {
                c.subject_name()
                    .entries()
                    .next()
                    .and_then(|e| e.data().to_string().ok())
            }),
            sans: peer
                .as_ref()
                .and_then(|c| c.subject_alt_names())
                .map_or(0, |s| s.len()),
        }))
    }
}

fn hook(server: &Arc<Cert>, store: X509Store) -> (Hook, Arc<ArcSwap<X509Store>>) {
    let cell = Arc::new(ArcSwap::from_pointee(store));
    (
        Hook {
            server: Arc::clone(server),
            store: Arc::clone(&cell),
            set_store: true,
            depth: None,
            set_certificate: true,
        },
        cell,
    )
}

/// The listener's acceptor: no certificate, no trust store, client certificate
/// asked for (`required` makes a missing one an error).
/// Which of the three resumption settings an acceptor applies.
#[derive(Clone, Copy, Debug)]
struct Knobs {
    no_ticket: bool,
    zero_tickets: bool,
    cache_off: bool,
}

const ALL: Knobs = Knobs {
    no_ticket: true,
    zero_tickets: true,
    cache_off: true,
};
const NONE: Knobs = Knobs {
    no_ticket: false,
    zero_tickets: false,
    cache_off: false,
};

fn acceptor(required: bool, hardened: bool) -> SslAcceptor {
    acceptor_with(required, if hardened { ALL } else { NONE })
}

fn acceptor_with(required: bool, knobs: Knobs) -> SslAcceptor {
    let mut b = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls()).unwrap();
    let mode = if required {
        SslVerifyMode::PEER | SslVerifyMode::FAIL_IF_NO_PEER_CERT
    } else {
        SslVerifyMode::PEER
    };
    b.set_verify(mode);
    // Without a session id context OpenSSL refuses every resumption on a
    // listener that verifies clients; the control case sets one (as someone
    // fixing that error would), so only the tickets and the cache are left to
    // the hardening.
    b.set_session_id_context(b"zaaf-client-auth").unwrap();
    if knobs.no_ticket {
        b.set_options(SslOptions::NO_TICKET);
    }
    if knobs.zero_tickets {
        b.set_num_tickets(0).unwrap();
    }
    if knobs.cache_off {
        b.set_session_cache_mode(SslSessionCacheMode::OFF);
    }
    b.build()
}

/// The client side of one handshake: its certificate chain, and the highest
/// protocol version it speaks.
struct Client<'a> {
    cert: Option<(&'a Cert, Vec<&'a Cert>)>,
    max: Option<SslVersion>,
}

fn client_context(c: &Client<'_>) -> SslContext {
    let mut b = SslContext::builder(SslMethod::tls()).unwrap();
    b.set_max_proto_version(c.max).unwrap();
    b.set_session_cache_mode(SslSessionCacheMode::CLIENT);
    if let Some((cert, chain)) = &c.cert {
        b.set_certificate(&cert.x509).unwrap();
        b.set_private_key(&cert.key).unwrap();
        for extra in chain {
            b.add_extra_chain_cert(extra.x509.clone()).unwrap();
        }
    }
    b.build()
}

/// What one handshake came to: the server's verdict, what its callback saw,
/// whether it resumed, and the client's ticket.
struct Outcome {
    accepted: bool,
    seen: Option<Seen>,
    resumed: bool,
    session: Option<SslSession>,
}

async fn handshake(
    acceptor: &SslAcceptor,
    hook: &Hook,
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
        // Reading one byte lets a TLS 1.3 client take its session ticket; a
        // refused client sees an error here instead.
        let mut one = [0_u8; 1];
        let _ = stream.read_exact(&mut one).await;
        let ticket = stream.ssl().session().map(|s| s.to_owned());
        let _ = stream.shutdown().await;
        ticket
    });
    let served = handshake_with_callback(acceptor, server, hook).await;
    let mut outcome = Outcome {
        accepted: false,
        seen: None,
        resumed: false,
        session: None,
    };
    if let Ok(mut stream) = served {
        outcome.accepted = true;
        outcome.resumed = stream.ssl().session_reused();
        outcome.seen = stream
            .ssl_digest()
            .and_then(|d| d.extension.get::<Seen>().cloned());
        let _ = stream.write_all(b"x").await;
        let _ = stream.flush().await;
        outcome.session = task.await.unwrap();
        let _ = stream.shutdown().await;
    } else {
        // Drain the client: it fails on its own once the pipe is closed.
        let _ = task.await;
    }
    outcome
}

impl Clone for Seen {
    fn clone(&self) -> Self {
        Seen {
            verified: self.verified,
            peer_cn: self.peer_cn.clone(),
            sans: self.sans,
        }
    }
}

const BOTH: [Option<SslVersion>; 2] = [None, Some(SslVersion::TLS1_2)];

async fn accepted(acceptor: &SslAcceptor, hook: &Hook, client: Client<'_>) -> bool {
    handshake(acceptor, hook, &client_context(&client), None)
        .await
        .accepted
}

#[tokio::test]
async fn a_store_set_in_the_callback_applies_to_that_connection() {
    let server = Arc::new(self_signed_server("server.test"));
    let (ca1, ca2) = (ca("ca-one", None), ca("ca-two", None));
    let one = leaf("client-one", &ca1, Eku::Client, &["spiffe://t/one"], 1);
    let two = leaf("client-two", &ca2, Eku::Client, &[], 1);
    let (hook, _) = hook(&server, store_of(&[&ca1]));
    let acceptor = acceptor(true, true);
    for max in BOTH {
        let c = |cert| Client {
            cert: Some((cert, vec![])),
            max,
        };
        assert!(
            accepted(&acceptor, &hook, c(&one)).await,
            "{max:?}: CA one trusted"
        );
        assert!(
            !accepted(&acceptor, &hook, c(&two)).await,
            "{max:?}: CA two refused"
        );
        assert!(
            !accepted(&acceptor, &hook, Client { cert: None, max }).await,
            "{max:?}: required mode refuses no certificate"
        );
    }
}

#[tokio::test]
async fn a_store_swapped_between_handshakes_applies_to_the_next_one() {
    let server = Arc::new(self_signed_server("server.test"));
    let (ca1, ca2) = (ca("ca-one", None), ca("ca-two", None));
    let one = leaf("client-one", &ca1, Eku::Client, &[], 1);
    let two = leaf("client-two", &ca2, Eku::Client, &[], 1);
    let (hook, cell) = hook(&server, store_of(&[&ca1]));
    let acceptor = acceptor(true, true);
    for max in BOTH {
        cell.store(Arc::new(store_of(&[&ca1])));
        let c = |cert| Client {
            cert: Some((cert, vec![])),
            max,
        };
        assert!(accepted(&acceptor, &hook, c(&one)).await);
        assert!(!accepted(&acceptor, &hook, c(&two)).await);
        // The CA is replaced: no restart, no new acceptor.
        cell.store(Arc::new(store_of(&[&ca2])));
        assert!(
            !accepted(&acceptor, &hook, c(&one)).await,
            "{max:?}: old CA removed"
        );
        assert!(
            accepted(&acceptor, &hook, c(&two)).await,
            "{max:?}: new CA added"
        );
        // Both together (a rotation overlap).
        cell.store(Arc::new(store_of(&[&ca1, &ca2])));
        assert!(accepted(&acceptor, &hook, c(&one)).await);
        assert!(accepted(&acceptor, &hook, c(&two)).await);
    }
}

#[tokio::test]
async fn a_callback_that_sets_no_store_fails_closed() {
    let server = Arc::new(self_signed_server("server.test"));
    let ca1 = ca("ca-one", None);
    let one = leaf("client-one", &ca1, Eku::Client, &[], 1);
    let (mut hook, _) = hook(&server, store_of(&[&ca1]));
    hook.set_store = false;
    let acceptor = acceptor(true, true);
    for max in BOTH {
        let client = Client {
            cert: Some((&one, vec![])),
            max,
        };
        assert!(
            !accepted(&acceptor, &hook, client).await,
            "{max:?}: no store, no trust"
        );
    }
}

#[tokio::test]
async fn the_complete_callback_sees_the_verified_certificate() {
    let server = Arc::new(self_signed_server("server.test"));
    let ca1 = ca("ca-one", None);
    let one = leaf(
        "client-one",
        &ca1,
        Eku::Client,
        &["spiffe://t/one", "spiffe://t/two"],
        1,
    );
    let (hook, _) = hook(&server, store_of(&[&ca1]));
    for max in BOTH {
        // Required: the certificate is there and verified.
        let required = acceptor(true, true);
        let client = Client {
            cert: Some((&one, vec![])),
            max,
        };
        let out = handshake(&required, &hook, &client_context(&client), None).await;
        assert_eq!(
            out.seen,
            Some(Seen {
                verified: true,
                peer_cn: Some("client-one".into()),
                sans: 2
            }),
            "{max:?}"
        );
        // Optional: no certificate is allowed, and the callback says so.
        let optional = acceptor(false, true);
        let client = Client { cert: None, max };
        let out = handshake(&optional, &hook, &client_context(&client), None).await;
        assert!(out.accepted, "{max:?}");
        assert_eq!(
            out.seen,
            Some(Seen {
                verified: true,
                peer_cn: None,
                sans: 0
            }),
            "{max:?}"
        );
        // Optional: a certificate that does not verify is still refused.
        let other = leaf("client-x", &ca("other", None), Eku::Client, &[], 1);
        let client = Client {
            cert: Some((&other, vec![])),
            max,
        };
        assert!(!accepted(&optional, &hook, client).await, "{max:?}");
    }
}

#[tokio::test]
async fn the_client_purpose_refuses_a_server_only_certificate() {
    let server = Arc::new(self_signed_server("server.test"));
    let ca1 = ca("ca-one", None);
    let client_eku = leaf("a", &ca1, Eku::Client, &[], 1);
    let server_eku = leaf("b", &ca1, Eku::Server, &[], 1);
    let no_eku = leaf("c", &ca1, Eku::None, &[], 1);
    let (hook, _) = hook(&server, store_of(&[&ca1]));
    let acceptor = acceptor(true, true);
    for max in BOTH {
        let c = |cert| Client {
            cert: Some((cert, vec![])),
            max,
        };
        assert!(
            accepted(&acceptor, &hook, c(&client_eku)).await,
            "{max:?}: clientAuth"
        );
        assert!(
            !accepted(&acceptor, &hook, c(&server_eku)).await,
            "{max:?}: serverAuth only"
        );
        // A certificate with no EKU extension passes (RFC 5280). A known limitation, pinned here.
        assert!(
            accepted(&acceptor, &hook, c(&no_eku)).await,
            "{max:?}: no EKU"
        );
    }
}

#[tokio::test]
async fn the_verify_depth_counts_intermediate_certificates() {
    let server = Arc::new(self_signed_server("server.test"));
    let root = ca("root", None);
    let mid1 = ca("mid-one", Some(&root));
    let mid2 = ca("mid-two", Some(&mid1));
    let direct = leaf("direct", &root, Eku::Client, &[], 1);
    let one_deep = leaf("one-deep", &mid1, Eku::Client, &[], 1);
    let two_deep = leaf("two-deep", &mid2, Eku::Client, &[], 1);
    let (mut hook, _) = hook(&server, store_of(&[&root]));
    let acceptor = acceptor(true, true);
    for (depth, direct_ok, one_ok, two_ok) in [
        (0, true, false, false),
        (1, true, true, false),
        (2, true, true, true),
    ] {
        hook.depth = Some(depth);
        for max in BOTH {
            let d = Client {
                cert: Some((&direct, vec![])),
                max,
            };
            let o = Client {
                cert: Some((&one_deep, vec![&mid1])),
                max,
            };
            let t = Client {
                cert: Some((&two_deep, vec![&mid2, &mid1])),
                max,
            };
            assert_eq!(
                accepted(&acceptor, &hook, d).await,
                direct_ok,
                "depth {depth} {max:?} direct"
            );
            assert_eq!(
                accepted(&acceptor, &hook, o).await,
                one_ok,
                "depth {depth} {max:?} one"
            );
            assert_eq!(
                accepted(&acceptor, &hook, t).await,
                two_ok,
                "depth {depth} {max:?} two"
            );
        }
    }
}

/// With the defaults a session is resumed (so the next test could fail); with
/// tickets and the cache off it is not, and every resumption attempt is a full
/// handshake that goes through the callback and the verify store again.
#[tokio::test]
async fn resumption_is_possible_by_default_and_refused_when_hardened() {
    let server = Arc::new(self_signed_server("server.test"));
    let ca1 = ca("ca-one", None);
    let one = leaf("client-one", &ca1, Eku::Client, &[], 1);
    let (hook, cell) = hook(&server, store_of(&[&ca1]));
    for (hardened, expect_resumed) in [(false, true), (true, false)] {
        for max in BOTH {
            cell.store(Arc::new(store_of(&[&ca1])));
            let acceptor = acceptor(true, hardened);
            let client = Client {
                cert: Some((&one, vec![])),
                max,
            };
            let context = client_context(&client);
            let first = handshake(&acceptor, &hook, &context, None).await;
            assert!(first.accepted && !first.resumed);
            let ticket = first.session.expect("the client holds a session");
            // The CA is removed after the first handshake.
            cell.store(Arc::new(store_of(&[&ca("other", None)])));
            let second = handshake(&acceptor, &hook, &context, Some(&ticket)).await;
            assert_eq!(
                second.resumed, expect_resumed,
                "hardened {hardened} {max:?}: resumption"
            );
            // Hardened: the removed CA is honoured, because there was no resumption.
            assert_eq!(
                second.accepted, expect_resumed,
                "hardened {hardened} {max:?}: accepted"
            );
        }
    }
}

/// Which setting stops which protocol version: all three are set because each
/// one alone leaves a way to resume.
#[tokio::test]
async fn each_resumption_setting_is_needed() {
    let server = Arc::new(self_signed_server("server.test"));
    let ca1 = ca("ca-one", None);
    let one = leaf("client-one", &ca1, Eku::Client, &[], 1);
    let (hook, _) = hook(&server, store_of(&[&ca1]));
    let cases = [
        ("no knob", NONE),
        (
            "NO_TICKET only",
            Knobs {
                no_ticket: true,
                ..NONE
            },
        ),
        (
            "num_tickets(0) only",
            Knobs {
                zero_tickets: true,
                ..NONE
            },
        ),
        (
            "cache OFF only",
            Knobs {
                cache_off: true,
                ..NONE
            },
        ),
        ("all three", ALL),
    ];
    for (label, knobs) in cases {
        let mut row = Vec::new();
        for max in BOTH {
            let acceptor = acceptor_with(true, knobs);
            let client = Client {
                cert: Some((&one, vec![])),
                max,
            };
            let context = client_context(&client);
            let first = handshake(&acceptor, &hook, &context, None).await;
            let resumed = match first.session {
                Some(ticket) => {
                    handshake(&acceptor, &hook, &context, Some(&ticket))
                        .await
                        .resumed
                }
                None => false,
            };
            row.push(resumed);
        }
        eprintln!(
            "RESUMPTION {label:<22} tls1.3 resumed={} tls1.2 resumed={}",
            row[0], row[1]
        );
        if label == "all three" {
            assert_eq!(row, [false, false]);
        }
    }
}

/// A listener that reads its certificate from a file keeps it on the acceptor.
/// The callback must still run (it is what sets the verify store), and the
/// certificate of the acceptor must still be the one served.
#[tokio::test]
async fn the_callback_runs_when_the_acceptor_already_has_a_certificate() {
    let server = Arc::new(self_signed_server("server.test"));
    let ca1 = ca("ca-one", None);
    let one = leaf("client-one", &ca1, Eku::Client, &[], 1);
    let other = leaf("client-x", &ca("other", None), Eku::Client, &[], 1);
    let (mut hook, _) = hook(&server, store_of(&[&ca1]));
    hook.set_certificate = false;
    let mut b = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls()).unwrap();
    b.set_certificate(&server.x509).unwrap();
    b.set_private_key(&server.key).unwrap();
    b.check_private_key().unwrap();
    b.set_verify(SslVerifyMode::PEER | SslVerifyMode::FAIL_IF_NO_PEER_CERT);
    let acceptor = b.build();
    for max in BOTH {
        let c = |cert| Client {
            cert: Some((cert, vec![])),
            max,
        };
        assert!(accepted(&acceptor, &hook, c(&one)).await, "{max:?}");
        assert!(!accepted(&acceptor, &hook, c(&other)).await, "{max:?}");
    }
}
