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
use openssl::x509::X509;
use openssl::x509::store::X509StoreBuilder;
use tokio::net::TcpStream;
use tokio_openssl::SslStream;

/// TCP connect plus TLS handshake, together.
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
/// ALPN wire format for exactly `h2`.
const ALPN_H2: &[u8] = b"\x02h2";

/// Builds the client TLS context for one connection attempt: the node's chain
/// and key (checked against each other), `trust` as the only trust store,
/// TLS 1.2 or newer, ALPN `h2`.
pub fn ssl_connector(
    chain: &[X509],
    key: &PKeyRef<Private>,
    trust: &[X509],
) -> Result<SslConnector, openssl::error::ErrorStack> {
    let mut builder = SslConnector::builder(SslMethod::tls_client())?;
    builder.set_min_proto_version(Some(SslVersion::TLS1_2))?;
    let mut store = X509StoreBuilder::new()?;
    for cert in trust {
        store.add_cert(cert.clone())?;
    }
    // Replaces the store `builder()` filled from the system default paths.
    builder.set_cert_store(store.build());
    let (leaf, intermediates) = chain
        .split_first()
        .ok_or_else(openssl::error::ErrorStack::get)?;
    builder.set_certificate(leaf)?;
    for cert in intermediates {
        builder.add_extra_chain_cert(cert.clone())?;
    }
    builder.set_private_key(key)?;
    builder.check_private_key()?;
    builder.set_alpn_protos(ALPN_H2)?;
    Ok(builder.build())
}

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
                Pin::new(&mut stream)
                    .connect()
                    .await
                    .map_err(|e| io::Error::other(e.to_string()))?;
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
