//! The only way this crate reaches the network: TCP plus OpenSSL, handed to
//! tonic as an established TLS stream (spec §4, option B). tonic is built
//! without any TLS feature, so it never sees a certificate or a key.

use std::future::Future;
use std::io;
use std::net::ToSocketAddrs;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::Duration;

use http::Uri;
use hyper_util::rt::TokioIo;
use openssl::pkey::{PKeyRef, Private};
use openssl::ssl::{SslConnector, SslMethod, SslVersion};
use openssl::x509::store::X509StoreBuilder;
use openssl::x509::{X509, X509VerifyResult};
use tokio::net::TcpStream;
use tokio_openssl::SslStream;

/// TCP connect plus TLS handshake, together.
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
/// ALPN wire format for exactly `h2`.
const ALPN_H2: &[u8] = b"\x02h2";
/// The stream carries private keys (E2 spec 9.3, D-D): nothing below TLS 1.3.
pub const MINIMUM_TLS: SslVersion = SslVersion::TLS1_3;

/// Builds the client TLS context for one connection attempt: the node's chain
/// and key (checked against each other), `trust` as the only trust store,
/// peer verification, TLS 1.3 or newer, ALPN `h2`. Host-name verification
/// against the server name is turned on per connection by `configure()`.
/// Errors name the step that failed; they never hold PEM or key bytes.
pub fn ssl_connector(
    chain: &[X509],
    key: &PKeyRef<Private>,
    trust: &[X509],
) -> io::Result<SslConnector> {
    let step = |what: &'static str| {
        move |error: openssl::error::ErrorStack| io::Error::other(format!("{what}: {error}"))
    };
    let (leaf, intermediates) = chain
        .split_first()
        .ok_or_else(|| other("the certificate chain is empty"))?;
    let mut builder = SslConnector::builder(SslMethod::tls_client())
        .map_err(step("cannot create the TLS context"))?;
    builder
        .set_min_proto_version(Some(MINIMUM_TLS))
        .map_err(step("cannot set the minimum TLS version"))?;
    let mut store = X509StoreBuilder::new().map_err(step("cannot create the trust store"))?;
    for cert in trust {
        store
            .add_cert(cert.clone())
            .map_err(step("cannot add a CA certificate"))?;
    }
    // Replaces the store `builder()` filled from the system default paths
    // (and `SSL_CERT_FILE` / `SSL_CERT_DIR`): `ca_file` is the only trust.
    builder.set_cert_store(store.build());
    builder
        .set_certificate(leaf)
        .map_err(step("cannot use the certificate"))?;
    for cert in intermediates {
        builder
            .add_extra_chain_cert(cert.clone())
            .map_err(step("cannot use an intermediate certificate"))?;
    }
    // OpenSSL compares the key with the certificate here already.
    builder
        .set_private_key(key)
        .map_err(step("the private key does not match the certificate"))?;
    builder
        .check_private_key()
        .map_err(step("the private key does not match the certificate"))?;
    builder
        .set_alpn_protos(ALPN_H2)
        .map_err(step("cannot offer ALPN h2"))?;
    Ok(builder.build())
}

/// A failed TLS handshake with the control plane. When the distributor's
/// certificate was refused, `verify_result` says why (unknown CA, name
/// mismatch, expired, ...) and the message includes it.
#[derive(Debug)]
pub struct HandshakeError {
    verify: Option<X509VerifyResult>,
    detail: String,
}

impl HandshakeError {
    /// OpenSSL's certificate verification result, when verification failed.
    pub fn verify_result(&self) -> Option<X509VerifyResult> {
        self.verify
    }
}

impl std::fmt::Display for HandshakeError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self.verify {
            Some(verify) => write!(
                f,
                "TLS handshake failed: the control plane certificate was refused: {}",
                verify.error_string()
            ),
            None => write!(f, "TLS handshake failed: {}", self.detail),
        }
    }
}

impl std::error::Error for HandshakeError {}

/// A `tower::Service<Uri>` for `Endpoint::connect_with_connector`.
#[derive(Clone)]
pub struct OpenSslConnector {
    tls: Arc<SslConnector>,
    server_name: Arc<str>,
}

impl OpenSslConnector {
    pub fn new(tls: SslConnector, server_name: &str) -> Self {
        Self {
            tls: Arc::new(tls),
            server_name: Arc::from(server_name),
        }
    }
}

fn other(message: &'static str) -> io::Error {
    io::Error::other(message)
}

impl tower::Service<Uri> for OpenSslConnector {
    type Response = TokioIo<SslStream<TcpStream>>;
    type Error = io::Error;
    type Future = Pin<Box<dyn Future<Output = Result<Self::Response, io::Error>> + Send>>;

    fn poll_ready(&mut self, _: &mut Context<'_>) -> Poll<Result<(), io::Error>> {
        Poll::Ready(Ok(()))
    }

    fn call(&mut self, uri: Uri) -> Self::Future {
        let tls = Arc::clone(&self.tls);
        let server_name = Arc::clone(&self.server_name);
        Box::pin(async move {
            if uri.scheme() != Some(&http::uri::Scheme::HTTPS) {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "the endpoint scheme must be https",
                ));
            }
            let host = uri.host().ok_or_else(|| other("endpoint has no host"))?;
            let host = host
                .trim_start_matches('[')
                .trim_end_matches(']')
                .to_string();
            let port = uri
                .port_u16()
                .ok_or_else(|| other("endpoint has no port"))?;
            let attempt = async move {
                let addresses: Vec<_> = tokio::task::spawn_blocking(move || {
                    (host.as_str(), port)
                        .to_socket_addrs()
                        .map(Iterator::collect::<Vec<_>>)
                })
                .await
                .map_err(|_| other("name resolution failed"))??;
                let mut last = other("endpoint resolved to no address");
                let mut tcp = None;
                for address in addresses {
                    match TcpStream::connect(address).await {
                        Ok(stream) => {
                            tcp = Some(stream);
                            break;
                        }
                        Err(error) => last = error,
                    }
                }
                let tcp = tcp.ok_or(last)?;
                tcp.set_nodelay(true)?;
                let ssl = tls
                    .configure()
                    .and_then(|c| c.into_ssl(&server_name))
                    .map_err(io::Error::other)?;
                let mut stream = SslStream::new(ssl, tcp).map_err(io::Error::other)?;
                if let Err(error) = Pin::new(&mut stream).connect().await {
                    let verify = stream.ssl().verify_result();
                    return Err(io::Error::other(HandshakeError {
                        verify: (verify != X509VerifyResult::OK).then_some(verify),
                        detail: error.to_string(),
                    }));
                }
                if stream.ssl().selected_alpn_protocol() != Some(b"h2") {
                    return Err(other("the control plane did not select ALPN h2"));
                }
                Ok(TokioIo::new(stream))
            };
            tokio::time::timeout(CONNECT_TIMEOUT, attempt)
                .await
                .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "connect timed out"))?
        })
    }
}

/// The client side of the TLS policy, against a local OpenSSL server with a
/// test CA generated at run time. No Python. Each refusal is checked for its
/// exact verification result, so a connector that stops verifying fails here.
#[cfg(test)]
mod tests {
    use std::path::Path;

    use openssl::pkey::PKey;
    use openssl::ssl::{AlpnError, Ssl, SslAcceptor, select_next_proto};
    use tokio::net::TcpListener;
    use tower::Service;

    use super::*;
    use crate::identity::testpki::{self, Ca};

    // X509_V_ERR_* values from OpenSSL's x509_vfy.h.
    const CERT_NOT_YET_VALID: i32 = 9;
    const CERT_HAS_EXPIRED: i32 = 10;
    const SELF_SIGNED_CERT_IN_CHAIN: i32 = 19;
    const UNABLE_TO_GET_ISSUER_CERT_LOCALLY: i32 = 20;
    const HOSTNAME_MISMATCH: i32 = 62;
    const IP_ADDRESS_MISMATCH: i32 = 64;
    const DAY: i64 = 86_400;
    /// Set in the child process of `environment_trust_is_never_used`.
    const TRUST_CHILD: &str = "ZAAF_CONNECTOR_TRUST_CHILD";

    struct Node {
        chain: Vec<X509>,
        key: PKey<openssl::pkey::Private>,
    }

    fn node(ca: &Ca) -> Node {
        let key = testpki::key();
        let leaf = testpki::leaf(ca, &["zaaf://node/edge-1"], 2, (0, 1), &key);
        Node {
            chain: vec![leaf],
            key,
        }
    }

    fn now() -> i64 {
        crate::identity::now_ms() as i64 / 1000
    }

    /// A key and a certificate for `cp.test` and `127.0.0.1`, issued by `ca`.
    fn server(ca: &Ca, validity: (i64, i64)) -> (X509, PKey<openssl::pkey::Private>) {
        let key = testpki::key();
        let cert = testpki::server_leaf(ca, "cp.test", "127.0.0.1", validity, &key);
        (cert, key)
    }

    fn valid() -> (i64, i64) {
        (now() - DAY, now() + DAY)
    }

    /// Accepts TLS on 127.0.0.1 until the runtime ends. Selects ALPN `h2`
    /// only when `alpn`; sends `extra` after the leaf.
    async fn serve(
        (cert, key): (X509, PKey<openssl::pkey::Private>),
        extra: Vec<X509>,
        alpn: bool,
    ) -> u16 {
        let mut builder = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls_server()).unwrap();
        builder.set_certificate(&cert).unwrap();
        for c in extra {
            builder.add_extra_chain_cert(c).unwrap();
        }
        builder.set_private_key(&key).unwrap();
        if alpn {
            builder.set_alpn_select_callback(|_, offered| {
                select_next_proto(ALPN_H2, offered).ok_or(AlpnError::NOACK)
            });
        }
        let acceptor = Arc::new(builder.build());
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        tokio::spawn(async move {
            while let Ok((tcp, _)) = listener.accept().await {
                let acceptor = Arc::clone(&acceptor);
                tokio::spawn(async move {
                    let ssl = Ssl::new(acceptor.context()).unwrap();
                    let mut stream = SslStream::new(ssl, tcp).unwrap();
                    if Pin::new(&mut stream).accept().await.is_ok() {
                        tokio::time::sleep(Duration::from_secs(5)).await;
                    }
                });
            }
        });
        port
    }

    /// Like `serve` with ALPN `h2`, but speaking at most `max`.
    async fn serve_at_most(
        max: SslVersion,
        (cert, key): (X509, PKey<openssl::pkey::Private>),
    ) -> u16 {
        let mut builder = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls_server()).unwrap();
        builder.set_certificate(&cert).unwrap();
        builder.set_private_key(&key).unwrap();
        builder.set_max_proto_version(Some(max)).unwrap();
        builder.set_alpn_select_callback(|_, offered| {
            select_next_proto(ALPN_H2, offered).ok_or(AlpnError::NOACK)
        });
        let acceptor = Arc::new(builder.build());
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        tokio::spawn(async move {
            while let Ok((tcp, _)) = listener.accept().await {
                let acceptor = Arc::clone(&acceptor);
                tokio::spawn(async move {
                    let ssl = Ssl::new(acceptor.context()).unwrap();
                    let mut stream = SslStream::new(ssl, tcp).unwrap();
                    if Pin::new(&mut stream).accept().await.is_ok() {
                        tokio::time::sleep(Duration::from_secs(5)).await;
                    }
                });
            }
        });
        port
    }

    async fn connect(
        node: &Node,
        trust: &[X509],
        server_name: &str,
        uri: &str,
    ) -> io::Result<TokioIo<SslStream<TcpStream>>> {
        let tls = ssl_connector(&node.chain, &node.key, trust).unwrap();
        OpenSslConnector::new(tls, server_name)
            .call(uri.parse().unwrap())
            .await
    }

    /// The certificate verification result of a refused handshake.
    fn verify_code(result: io::Result<TokioIo<SslStream<TcpStream>>>) -> i32 {
        let error = result.expect_err("the handshake must be refused");
        let handshake = error
            .get_ref()
            .and_then(|e| e.downcast_ref::<HandshakeError>())
            .unwrap_or_else(|| panic!("not a handshake error: {error}"));
        let verify = handshake
            .verify_result()
            .unwrap_or_else(|| panic!("not a verification failure: {error}"));
        assert!(
            error.to_string().contains(verify.error_string()),
            "the message says why: {error}"
        );
        verify.as_raw()
    }

    fn https(port: u16) -> String {
        format!("https://127.0.0.1:{port}")
    }

    #[tokio::test]
    async fn a_trusted_server_that_selects_h2_is_accepted_by_name_and_by_ip() {
        let ca = testpki::ca_named("trusted CA");
        let port = serve(server(&ca, valid()), vec![], true).await;
        for name in ["cp.test", "127.0.0.1"] {
            let stream = connect(
                &node(&ca),
                std::slice::from_ref(&ca.cert),
                name,
                &https(port),
            )
            .await
            .unwrap_or_else(|e| panic!("{name}: {e}"));
            assert_eq!(
                stream.inner().ssl().selected_alpn_protocol(),
                Some(&b"h2"[..])
            );
        }
    }

    #[tokio::test]
    async fn the_node_refuses_a_stream_below_tls_13() {
        let ca = testpki::ca_named("trusted CA");
        let trust = [ca.cert.clone()];
        let port = serve_at_most(SslVersion::TLS1_2, server(&ca, valid())).await;
        let error = connect(&node(&ca), &trust, "cp.test", &https(port))
            .await
            .expect_err("a TLS 1.2 server must be refused");
        let handshake = error
            .get_ref()
            .and_then(|e| e.downcast_ref::<HandshakeError>())
            .unwrap_or_else(|| panic!("not a handshake error: {error}"));
        assert!(
            handshake.verify_result().is_none(),
            "the refusal is about the protocol, not the certificate: {error}"
        );
        let port = serve_at_most(SslVersion::TLS1_3, server(&ca, valid())).await;
        let stream = connect(&node(&ca), &trust, "cp.test", &https(port))
            .await
            .unwrap();
        assert_eq!(stream.inner().ssl().version_str(), "TLSv1.3");
    }

    #[tokio::test]
    async fn a_server_certificate_from_another_ca_is_refused() {
        let trusted = testpki::ca_named("trusted CA");
        let other = testpki::ca_named("other CA");
        let node = node(&trusted);
        let trust = [trusted.cert.clone()];
        let port = serve(server(&other, valid()), vec![], true).await;
        let result = connect(&node, &trust, "cp.test", &https(port)).await;
        assert_eq!(verify_code(result), UNABLE_TO_GET_ISSUER_CERT_LOCALLY);
        // Sending the other root along does not make it trusted.
        let port = serve(server(&other, valid()), vec![other.cert.clone()], true).await;
        let result = connect(&node, &trust, "cp.test", &https(port)).await;
        assert_eq!(verify_code(result), SELF_SIGNED_CERT_IN_CHAIN);
    }

    /// `SSL_CERT_FILE` and `SSL_CERT_DIR` point at the server's CA, and a
    /// plain OpenSSL client with the default paths trusts it; the connector
    /// still refuses it. The environment is process-wide, so the check runs
    /// in a child process of this test binary.
    #[test]
    fn system_and_environment_trust_are_never_used() {
        if let Some(dir) = std::env::var_os(TRUST_CHILD) {
            return environment_trust_child(Path::new(&dir));
        }
        let dir = testpki::dir("env-trust");
        let other = testpki::ca_named("environment CA");
        let (cert, key) = server(&other, valid());
        let pem = other.cert.to_pem().unwrap();
        std::fs::write(dir.join("ca.pem"), &pem).unwrap();
        std::fs::create_dir_all(dir.join("certs")).unwrap();
        let hashed = format!("{:08x}.0", other.cert.subject_name_hash());
        std::fs::write(dir.join("certs").join(hashed), &pem).unwrap();
        std::fs::write(dir.join("server.crt"), cert.to_pem().unwrap()).unwrap();
        std::fs::write(
            dir.join("server.key"),
            key.private_key_to_pem_pkcs8().unwrap(),
        )
        .unwrap();
        let output = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "connector::tests::system_and_environment_trust_are_never_used",
                "--exact",
                "--nocapture",
                "--test-threads=1",
            ])
            .env(TRUST_CHILD, &dir)
            .env("SSL_CERT_FILE", dir.join("ca.pem"))
            .env("SSL_CERT_DIR", dir.join("certs"))
            .output()
            .unwrap();
        let text = String::from_utf8_lossy(&output.stdout).into_owned()
            + &String::from_utf8_lossy(&output.stderr);
        std::fs::remove_dir_all(&dir).unwrap();
        assert!(output.status.success(), "child failed:\n{text}");
        assert!(text.contains("1 passed"), "the child ran the test:\n{text}");
    }

    fn environment_trust_child(dir: &Path) {
        let read = |name: &str| std::fs::read(dir.join(name)).unwrap();
        let cert = X509::from_pem(&read("server.crt")).unwrap();
        let key = PKey::private_key_from_pem(&read("server.key")).unwrap();
        let trusted = testpki::ca_named("trusted CA");
        let node = node(&trusted);
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        runtime.block_on(async {
            let port = serve((cert, key), vec![], true).await;
            // Control: OpenSSL's default paths (the environment) trust the server.
            let mut plain = SslConnector::builder(SslMethod::tls_client()).unwrap();
            plain.set_alpn_protos(ALPN_H2).unwrap();
            let plain = OpenSslConnector::new(plain.build(), "cp.test")
                .call(https(port).parse().unwrap())
                .await;
            assert!(
                plain.is_ok(),
                "the environment trust store is not in effect: {:?}",
                plain.err()
            );
            let result = connect(
                &node,
                std::slice::from_ref(&trusted.cert),
                "cp.test",
                &https(port),
            )
            .await;
            assert_eq!(verify_code(result), UNABLE_TO_GET_ISSUER_CERT_LOCALLY);
        });
    }

    #[tokio::test]
    async fn a_server_name_the_certificate_does_not_name_is_refused() {
        let ca = testpki::ca_named("trusted CA");
        let port = serve(server(&ca, valid()), vec![], true).await;
        for (name, code) in [
            ("control.example", HOSTNAME_MISMATCH),
            ("xcp.test", HOSTNAME_MISMATCH),
            ("cp.tes", HOSTNAME_MISMATCH),
            ("sub.cp.test", HOSTNAME_MISMATCH),
            ("test", HOSTNAME_MISMATCH),
            ("127.0.0.2", IP_ADDRESS_MISMATCH),
        ] {
            let result = connect(
                &node(&ca),
                std::slice::from_ref(&ca.cert),
                name,
                &https(port),
            )
            .await;
            assert_eq!(verify_code(result), code, "{name}");
        }
    }

    #[tokio::test]
    async fn an_expired_or_not_yet_valid_server_certificate_is_refused() {
        let ca = testpki::ca_named("trusted CA");
        for (validity, code) in [
            ((now() - 3 * DAY, now() - DAY), CERT_HAS_EXPIRED),
            ((now() + DAY, now() + 3 * DAY), CERT_NOT_YET_VALID),
        ] {
            let port = serve(server(&ca, validity), vec![], true).await;
            let result = connect(
                &node(&ca),
                std::slice::from_ref(&ca.cert),
                "cp.test",
                &https(port),
            )
            .await;
            assert_eq!(verify_code(result), code);
        }
    }

    #[tokio::test]
    async fn a_server_that_does_not_select_h2_is_refused() {
        let ca = testpki::ca_named("trusted CA");
        let port = serve(server(&ca, valid()), vec![], false).await;
        let error = connect(
            &node(&ca),
            std::slice::from_ref(&ca.cert),
            "cp.test",
            &https(port),
        )
        .await
        .expect_err("refused");
        assert_eq!(
            error.to_string(),
            "the control plane did not select ALPN h2"
        );
    }

    #[tokio::test]
    async fn only_https_endpoints_are_dialled() {
        let ca = testpki::ca_named("trusted CA");
        let port = serve(server(&ca, valid()), vec![], true).await;
        for uri in [format!("http://127.0.0.1:{port}"), "127.0.0.1:1".into()] {
            let error = connect(&node(&ca), std::slice::from_ref(&ca.cert), "cp.test", &uri)
                .await
                .expect_err("refused");
            assert_eq!(error.kind(), io::ErrorKind::InvalidInput, "{uri}");
            assert_eq!(error.to_string(), "the endpoint scheme must be https");
        }
    }

    #[test]
    fn an_empty_chain_or_a_foreign_key_is_refused_with_a_reason() {
        let ca = testpki::ca_named("trusted CA");
        let node = node(&ca);
        let error =
            ssl_connector(&[], &node.key, std::slice::from_ref(&ca.cert)).expect_err("refused");
        assert_eq!(error.to_string(), "the certificate chain is empty");
        let error = ssl_connector(&node.chain, &testpki::key(), std::slice::from_ref(&ca.cert))
            .expect_err("refused");
        assert!(
            error
                .to_string()
                .starts_with("the private key does not match the certificate"),
            "{error}"
        );
    }
}
