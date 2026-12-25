//! Spike S1 (spec O1 and O14): a Pingora `TlsAccept::certificate_callback`
//! that reads its certificate from an `ArcSwap` cell serves the new
//! certificate to the next handshake, on an acceptor that has none.

use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};

use arc_swap::ArcSwap;
use async_trait::async_trait;
use openssl::asn1::Asn1Time;
use openssl::ec::{EcGroup, EcKey};
use openssl::hash::MessageDigest;
use openssl::nid::Nid;
use openssl::pkey::{PKey, Private};
use openssl::ssl::{Ssl, SslAcceptor, SslContext, SslMethod};
use openssl::x509::{X509, X509Builder, X509NameBuilder};
use pingora::listeners::TlsAccept;
use pingora::protocols::tls::server::handshake_with_callback;
use pingora::protocols::tls::{SslStream, TlsRef};
use pingora::tls::ext;

struct Leaf {
    cert: X509,
    key: PKey<Private>,
}

/// A self-signed certificate for `common_name`, valid for a day.
fn leaf(common_name: &str) -> Leaf {
    let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
    let key = PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap();
    let mut name = X509NameBuilder::new().unwrap();
    name.append_entry_by_text("CN", common_name).unwrap();
    let name = name.build();
    let mut builder = X509Builder::new().unwrap();
    builder.set_version(2).unwrap();
    builder.set_subject_name(&name).unwrap();
    builder.set_issuer_name(&name).unwrap();
    builder.set_pubkey(&key).unwrap();
    builder
        .set_not_before(&Asn1Time::days_from_now(0).unwrap())
        .unwrap();
    builder
        .set_not_after(&Asn1Time::days_from_now(1).unwrap())
        .unwrap();
    builder.sign(&key, MessageDigest::sha256()).unwrap();
    Leaf {
        cert: builder.build(),
        key,
    }
}

/// Serves the certificate in `cell`; counts how often Pingora asked for it.
struct CellAccept {
    cell: Arc<ArcSwap<Leaf>>,
    calls: Arc<AtomicUsize>,
}

#[async_trait]
impl TlsAccept for CellAccept {
    async fn certificate_callback(&self, ssl: &mut TlsRef) {
        self.calls.fetch_add(1, Ordering::SeqCst);
        let leaf = self.cell.load();
        ext::ssl_use_certificate(ssl, &leaf.cert).unwrap();
        ext::ssl_use_private_key(ssl, &leaf.key).unwrap();
    }
}

/// Selects nothing: a callback that forgets to set a certificate.
struct EmptyAccept;

#[async_trait]
impl TlsAccept for EmptyAccept {}

/// The common name of the certificate the peer presented.
fn common_name(ssl: &openssl::ssl::SslRef) -> Option<String> {
    let peer = ssl.peer_certificate()?;
    let entry = peer.subject_name().entries().next()?;
    entry.data().to_string().ok()
}

/// One full handshake over an in-memory pipe. Returns the common name of the
/// certificate the client saw, or `None` when either side failed.
async fn handshake(
    acceptor: &SslAcceptor,
    callbacks: &(dyn TlsAccept + Send + Sync),
) -> Option<String> {
    let (client, server) = tokio::io::duplex(64 * 1024);
    let (done, finished) = tokio::sync::oneshot::channel::<()>();
    let client_task = tokio::spawn(async move {
        let context = SslContext::builder(SslMethod::tls()).unwrap().build();
        let mut stream = SslStream::new(Ssl::new(&context).unwrap(), client).unwrap();
        let seen = match stream.connect().await {
            Ok(()) => common_name(stream.ssl()),
            Err(_) => None,
        };
        // A TLS 1.3 client is finished before the server has sent its session tickets: keep the stream
        // (and the pipe) open until the server side is done, or the server's handshake fails with a
        // broken pipe.
        let _ = finished.await;
        drop(stream);
        seen
    });
    let served = handshake_with_callback(acceptor, server, callbacks).await;
    let _ = done.send(());
    let seen = client_task.await.unwrap();
    served.ok().and(seen)
}

fn acceptor_without_certificate() -> SslAcceptor {
    SslAcceptor::mozilla_intermediate_v5(SslMethod::tls())
        .unwrap()
        .build()
}

#[tokio::test]
async fn the_next_handshake_serves_the_swapped_certificate() {
    let cell = Arc::new(ArcSwap::from_pointee(leaf("first.test")));
    let calls = Arc::new(AtomicUsize::new(0));
    let accept = CellAccept {
        cell: Arc::clone(&cell),
        calls: Arc::clone(&calls),
    };
    let acceptor = acceptor_without_certificate();

    assert_eq!(
        handshake(&acceptor, &accept).await.as_deref(),
        Some("first.test")
    );
    cell.store(Arc::new(leaf("second.test")));
    assert_eq!(
        handshake(&acceptor, &accept).await.as_deref(),
        Some("second.test")
    );
    // O14: the callback ran once per full handshake, with no certificate on the acceptor.
    assert_eq!(calls.load(Ordering::SeqCst), 2);
}

#[tokio::test]
async fn a_callback_that_sets_no_certificate_fails_the_handshake() {
    let acceptor = acceptor_without_certificate();
    assert_eq!(handshake(&acceptor, &EmptyAccept).await, None);
}

#[tokio::test]
async fn concurrent_handshakes_each_see_one_whole_certificate() {
    let cell = Arc::new(ArcSwap::from_pointee(leaf("a.test")));
    let accept = Arc::new(CellAccept {
        cell: Arc::clone(&cell),
        calls: Arc::new(AtomicUsize::new(0)),
    });
    let acceptor = Arc::new(acceptor_without_certificate());
    let swapper = {
        let cell = Arc::clone(&cell);
        tokio::spawn(async move {
            for i in 0..20 {
                cell.store(Arc::new(leaf(if i % 2 == 0 { "b.test" } else { "a.test" })));
                tokio::task::yield_now().await;
            }
        })
    };
    let mut tasks = Vec::new();
    for _ in 0..20 {
        let (acceptor, accept) = (Arc::clone(&acceptor), Arc::clone(&accept));
        tasks.push(tokio::spawn(async move {
            handshake(&acceptor, accept.as_ref()).await
        }));
    }
    for task in tasks {
        let seen = task.await.unwrap();
        assert!(
            matches!(seen.as_deref(), Some("a.test" | "b.test")),
            "{seen:?}"
        );
    }
    swapper.await.unwrap();
}
