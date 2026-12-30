//! Downstream client certificates on a listener (spec 8): the trust
//! bundle a listener verifies client certificates against, swapped without a
//! restart; the per-handshake hook that applies it; and the reading of the
//! verified certificate into what the request path needs.
//!
//! How it works (the spike `tests/client_auth_spike.rs` shows each point on
//! the pinned Pingora and `openssl`):
//! * Pingora calls `certificate_callback` on every full handshake, and a
//!   verify store set there applies to that connection only. A bundle swapped
//!   between two handshakes applies to the second.
//! * The acceptor of a listener with `client_auth` never resumes a session
//!   (no tickets, no session cache), so a handshake always meets the
//!   callback and a CA that was removed cannot be honoured through a ticket.
//! * `handshake_complete_callback` sees the verified peer certificate; what it
//!   returns is stored in the connection's `SslDigest.extension`, from where
//!   the request path reads it for every request.
//! * A connection verified under a CA that was removed later is refused by a
//!   generation counter, compared per request (one atomic load).

use std::collections::BTreeSet;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, OnceLock};

use arc_swap::ArcSwap;
use async_trait::async_trait;
use gateway_config::{ClientAuthMode, Problem};
use gateway_policy::{ClientCertEvidence, ClientCertInfo, ClientCertReason, MAX_SANS, TrustStamp};
use openssl::asn1::{Asn1Time, Asn1TimeRef};
use openssl::hash::{MessageDigest, hash};
use openssl::ssl::{Ssl, SslAcceptorBuilder, SslOptions, SslSessionCacheMode, SslVerifyMode};
use openssl::x509::store::{X509Store, X509StoreBuilder};
use openssl::x509::{X509, X509Ref, X509VerifyResult};
use pingora::listeners::TlsAccept;
use pingora::protocols::tls::TlsRef;
use pingora::tls::ext;

use crate::cert_cell::{CertCell, install_leaf};
use crate::tls::TLS_INVALID;

/// Most certificates one trust bundle holds.
pub const MAX_CA_CERTS: usize = 50;

/// The session id context of every listener with `client_auth`. OpenSSL
/// refuses a resumption on a listener that verifies clients without one; it
/// is set so the refusal is the deliberate one of the hardening below, and
/// never a silent default.
const SESSION_ID_CONTEXT: &[u8] = b"zaaf-client-auth";

/// A parsed trust bundle: the store handed to OpenSSL and the identity of
/// each certificate in it.
pub struct TrustBundle {
    store: X509Store,
    /// SHA-256 of each certificate's DER form, lower-case hex.
    members: BTreeSet<String>,
    earliest_not_after_unix: Option<f64>,
}

impl std::fmt::Debug for TrustBundle {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "TrustBundle({} certificates)", self.members.len())
    }
}

/// `TLS_INVALID` at `pointer`, never carrying bytes of the bundle.
fn invalid(pointer: &str, message: &str) -> Problem {
    Problem::new(TLS_INVALID, pointer, message)
}

pub(crate) fn hex(bytes: &[u8]) -> String {
    use std::fmt::Write;
    bytes
        .iter()
        .fold(String::with_capacity(bytes.len() * 2), |mut out, b| {
            let _ = write!(out, "{b:02x}");
            out
        })
}

fn unix_seconds(time: &Asn1TimeRef) -> Option<i64> {
    let diff = Asn1Time::from_unix(0).ok()?.diff(time).ok()?;
    Some(i64::from(diff.days) * 86_400 + i64::from(diff.secs))
}

/// Whether the text holds a PEM block of a private key (`PRIVATE KEY`,
/// `RSA PRIVATE KEY`, `EC PRIVATE KEY`, `ENCRYPTED PRIVATE KEY`, ...). Only the
/// label of the block is looked at.
fn holds_private_key(pem: &[u8]) -> bool {
    const BEGIN: &[u8] = b"-----BEGIN ";
    let mut rest = pem;
    while let Some(at) = rest.windows(BEGIN.len()).position(|w| w == BEGIN) {
        rest = &rest[at + BEGIN.len()..];
        let label_end = rest
            .windows(5)
            .position(|w| w == b"-----")
            .unwrap_or(rest.len());
        if rest[..label_end]
            .to_ascii_uppercase()
            .windows(b"PRIVATE KEY".len())
            .any(|w| w == b"PRIVATE KEY")
        {
            return true;
        }
    }
    false
}

impl TrustBundle {
    /// One to [`MAX_CA_CERTS`] PEM certificates and no key material. `noun`
    /// names the source in the message ("the CA file", "the CA secret").
    pub fn from_pem(pem: &[u8], pointer: &str, noun: &str) -> Result<Self, Problem> {
        if holds_private_key(pem) {
            return Err(invalid(pointer, &format!("{noun} holds key material")));
        }
        let certs = match X509::stack_from_pem(pem) {
            Ok(certs) if !certs.is_empty() => certs,
            _ => {
                return Err(invalid(
                    pointer,
                    &format!("{noun} is not a PEM certificate bundle"),
                ));
            }
        };
        if certs.len() > MAX_CA_CERTS {
            return Err(invalid(
                pointer,
                &format!("{noun} holds more than {MAX_CA_CERTS} certificates"),
            ));
        }
        let mut builder = X509StoreBuilder::new().map_err(|_| {
            invalid(
                pointer,
                "the TLS library could not prepare the trust bundle",
            )
        })?;
        let mut members = BTreeSet::new();
        let mut earliest: Option<i64> = None;
        for cert in &certs {
            let digest = cert.digest(MessageDigest::sha256()).map_err(|_| {
                invalid(pointer, &format!("{noun} holds an unreadable certificate"))
            })?;
            members.insert(hex(&digest));
            builder
                .add_cert(cert.clone())
                .map_err(|_| invalid(pointer, &format!("{noun} holds an unusable certificate")))?;
            if let Some(at) = unix_seconds(cert.not_after()) {
                earliest = Some(earliest.map_or(at, |e: i64| e.min(at)));
            }
        }
        Ok(Self {
            store: builder.build(),
            members,
            earliest_not_after_unix: earliest.map(|e| e as f64),
        })
    }

    pub fn len(&self) -> usize {
        self.members.len()
    }

    pub fn is_empty(&self) -> bool {
        self.members.is_empty()
    }

    /// The earliest `notAfter` among the certificates (Unix seconds), for
    /// the expiry gauge.
    pub fn earliest_not_after_unix(&self) -> Option<f64> {
        self.earliest_not_after_unix
    }

    /// Whether every certificate of `older` is also in this bundle: adding a
    /// CA never invalidates a connection verified under the older bundle.
    fn keeps_every_member_of(&self, older: &TrustBundle) -> bool {
        older.members.is_subset(&self.members)
    }
}

/// A listener's trust bundle, replaced as a whole, and the generation counter
/// of the connections verified under it.
pub struct TrustCell {
    bundle: ArcSwap<TrustBundle>,
    generation: Arc<AtomicU64>,
}

impl TrustCell {
    pub fn new(bundle: TrustBundle) -> Self {
        Self {
            bundle: ArcSwap::from_pointee(bundle),
            generation: Arc::new(AtomicU64::new(1)),
        }
    }

    pub fn current(&self) -> Arc<TrustBundle> {
        self.bundle.load_full()
    }

    pub fn generation(&self) -> u64 {
        self.generation.load(Ordering::Acquire)
    }

    /// The stamp for a handshake that starts now. The generation is read
    /// before the bundle and `replace` stores the bundle before it counts
    /// up, so a handshake that races a replacement is stamped with the older
    /// generation at worst: its connection is refused once, never kept past a
    /// removed CA.
    fn stamp_and_bundle(&self) -> (TrustStamp, Arc<TrustBundle>) {
        let verified_under = self.generation.load(Ordering::Acquire);
        let bundle = self.bundle.load_full();
        (
            TrustStamp {
                verified_under,
                current: Arc::clone(&self.generation),
            },
            bundle,
        )
    }

    /// Swaps the bundle in. The generation counts up unless the new bundle
    /// holds every certificate of the old one: removing or replacing a CA
    /// invalidates the connections verified under it; adding one does not,
    /// and reloading the same bundle changes nothing.
    pub fn replace(&self, bundle: TrustBundle) {
        let keeps = bundle.keeps_every_member_of(&self.bundle.load());
        self.bundle.store(Arc::new(bundle));
        if !keeps {
            self.generation.fetch_add(1, Ordering::AcqRel);
        }
    }
}

/// Applies a listener's `client_auth` to its acceptor: ask for a certificate
/// (and insist on one in `required` mode), the chain depth, and no session
/// resumption of any kind. Spec 8.5: `SSL_OP_NO_TICKET` alone does not stop
/// TLS 1.3 tickets, and the session cache alone does not stop TLS 1.2
/// resumption, so all three settings are applied; the spike shows that
/// together they stop both. A renegotiation is refused too: the certificate
/// verified at the handshake stays the only one the connection has.
pub fn harden(
    builder: &mut SslAcceptorBuilder,
    mode: ClientAuthMode,
    max_chain_depth: u8,
) -> Result<(), openssl::error::ErrorStack> {
    builder.set_verify(match mode {
        ClientAuthMode::Optional => SslVerifyMode::PEER,
        ClientAuthMode::Required => SslVerifyMode::PEER | SslVerifyMode::FAIL_IF_NO_PEER_CERT,
    });
    builder.set_verify_depth(u32::from(max_chain_depth));
    builder.set_session_id_context(SESSION_ID_CONTEXT)?;
    builder.set_options(SslOptions::NO_TICKET | SslOptions::NO_RENEGOTIATION);
    builder.set_num_tickets(0)?;
    builder.set_session_cache_mode(SslSessionCacheMode::OFF);
    Ok(())
}

/// The per-connection slot that carries the stamp from the certificate
/// callback to the completion callback.
fn stamp_slot() -> openssl::ex_data::Index<Ssl, TrustStamp> {
    static SLOT: OnceLock<openssl::ex_data::Index<Ssl, TrustStamp>> = OnceLock::new();
    *SLOT.get_or_init(|| Ssl::new_ex_index().expect("an SSL ex_data index"))
}

/// Pingora's per-handshake hook of a listener with `client_auth`.
pub struct ClientAuthAccept {
    trust: Arc<TrustCell>,
    /// The listener's certificate when it comes from a cell (`tls.*_ref`);
    /// `None` when the acceptor holds it (`tls.*_file`).
    leaf: Option<Arc<CertCell>>,
}

impl ClientAuthAccept {
    pub fn new(trust: Arc<TrustCell>, leaf: Option<Arc<CertCell>>) -> Self {
        Self { trust, leaf }
    }
}

#[async_trait]
impl TlsAccept for ClientAuthAccept {
    async fn certificate_callback(&self, ssl: &mut TlsRef) {
        if let Some(cell) = &self.leaf {
            install_leaf(ssl, &cell.current());
        }
        let (stamp, bundle) = self.trust.stamp_and_bundle();
        // Without a verify store a presented certificate cannot verify, so a
        // failure here fails the handshake closed; the stamp is then never
        // set, and a connection that somehow completes is refused for it.
        if ext::ssl_set_verify_cert_store(ssl, &bundle.store).is_ok() {
            ssl.set_ex_data(stamp_slot(), stamp);
        }
    }

    async fn handshake_complete_callback(
        &self,
        ssl: &TlsRef,
    ) -> Option<Arc<dyn std::any::Any + Send + Sync>> {
        let peer = ssl.peer_certificate()?;
        let evidence = if ssl.verify_result() != X509VerifyResult::OK {
            ClientCertEvidence::Refused(ClientCertReason::Untrusted)
        } else {
            match ssl.ex_data(stamp_slot()) {
                None => ClientCertEvidence::Refused(ClientCertReason::Untrusted),
                Some(stamp) => read_certificate(&peer, stamp.clone()),
            }
        };
        Some(Arc::new(evidence))
    }
}

/// A DNS name as the mapping rules write it: ASCII lower case, and without
/// the one trailing dot of a fully qualified name. Rules are compared exactly,
/// so a certificate that spells `Orders.Acme.Test.` matches the rule
/// `orders.acme.test`.
fn normalise_dns(name: &str) -> String {
    let lower = name.to_ascii_lowercase();
    match lower.strip_suffix('.') {
        Some(stripped) => stripped.to_string(),
        None => lower,
    }
}

/// What the request path needs from a verified certificate. A certificate
/// with more than [`MAX_SANS`] names of one kind, or one that cannot be read,
/// is refused (fail closed).
pub fn read_certificate(cert: &X509Ref, trust: TrustStamp) -> ClientCertEvidence {
    let malformed = || ClientCertEvidence::Refused(ClientCertReason::Malformed);
    let (Ok(cert_digest), Ok(spki_der)) = (
        cert.digest(MessageDigest::sha256()),
        cert.public_key().and_then(|key| key.public_key_to_der()),
    ) else {
        return malformed();
    };
    let Ok(spki_digest) = hash(MessageDigest::sha256(), &spki_der) else {
        return malformed();
    };
    let Some(not_after_unix) = unix_seconds(cert.not_after()) else {
        return malformed();
    };
    let mut san_uris = Vec::new();
    let mut san_dns = Vec::new();
    for name in cert
        .subject_alt_names()
        .iter()
        .flat_map(|names| names.iter())
    {
        if let Some(uri) = name.uri() {
            san_uris.push(uri.to_string());
        } else if let Some(dns) = name.dnsname() {
            san_dns.push(normalise_dns(dns));
        }
    }
    if san_uris.len() > MAX_SANS || san_dns.len() > MAX_SANS {
        return malformed();
    }
    ClientCertEvidence::Verified(ClientCertInfo {
        cert_sha256: hex(&cert_digest),
        spki_sha256: hex(&spki_digest),
        san_uris,
        san_dns,
        not_after_unix,
        trust,
    })
}
