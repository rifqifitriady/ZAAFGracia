//! TLS material for `serve`: listener certificates and keys, and upstream CA
//! bundles. Everything is read once at startup; nothing here runs on the
//! request path. Messages never contain file paths, file contents or key
//! material.

use std::cmp::Ordering;
use std::sync::Arc;

use gateway_config::{CompiledBackend, CompiledListener, ListenerTls, Problem};
use openssl::asn1::Asn1Time;
use openssl::pkey::{PKey, Private};
use openssl::ssl::{SslAcceptor, SslMethod};
use openssl::x509::X509;
use pingora::listeners::tls::TlsSettings;
use pingora::protocols::ALPN;
use pingora::protocols::tls::CaType;

/// A TLS file is missing or cannot be read. `serve` exits 3.
pub const TLS_UNAVAILABLE: &str = "TLS_UNAVAILABLE";
/// A TLS file was read but cannot be used (bad PEM, key does not match the
/// certificate, certificate expired). `serve` exits 1.
pub const TLS_INVALID: &str = "TLS_INVALID";

/// Trusted CA certificates for one upstream, shared with every peer.
pub type CaBundle = Arc<CaType>;

/// Builds the TLS settings of every HTTPS listener, in listener order
/// (`None` for plaintext listeners). ALPN offers `h2` and `http/1.1` when the
/// listener has `http2: true`, otherwise only `http/1.1`.
pub fn listener_tls(listeners: &[CompiledListener]) -> Result<Vec<Option<TlsSettings>>, Problem> {
    listeners
        .iter()
        .enumerate()
        .map(|(i, listener)| match &listener.tls {
            Some(tls) => listener_settings(i, tls, listener.http2).map(Some),
            None => Ok(None),
        })
        .collect()
}

/// Loads the `ca_file` of every TLS backend, in backend order (`None` when
/// the backend is plaintext or uses the system trust store).
pub fn backend_cas(backends: &[CompiledBackend]) -> Result<Vec<Option<CaBundle>>, Problem> {
    backends
        .iter()
        .enumerate()
        .map(|(i, backend)| {
            let Some(ca_file) = backend.tls.as_ref().and_then(|t| t.ca_file.as_deref()) else {
                return Ok(None);
            };
            let pointer = format!("/spec/backends/{i}/tls/ca_file");
            let pem = read(ca_file, &pointer, "CA file")?;
            match X509::stack_from_pem(&pem) {
                Ok(certs) if !certs.is_empty() => Ok(Some(Arc::new(certs.into_boxed_slice()))),
                _ => Err(Problem::new(
                    TLS_INVALID,
                    pointer,
                    "CA file is not a PEM certificate bundle",
                )),
            }
        })
        .collect()
}

fn listener_settings(index: usize, tls: &ListenerTls, http2: bool) -> Result<TlsSettings, Problem> {
    let cert_pointer = format!("/spec/listeners/{index}/tls/certificate_file");
    let key_pointer = format!("/spec/listeners/{index}/tls/private_key_file");
    let cert_pem = read(&tls.certificate_file, &cert_pointer, "certificate file")?;
    let key_pem = read(&tls.private_key_file, &key_pointer, "private key file")?;

    let chain = match X509::stack_from_pem(&cert_pem) {
        Ok(chain) if !chain.is_empty() => chain,
        _ => {
            return Err(Problem::new(
                TLS_INVALID,
                cert_pointer,
                "certificate file is not a PEM certificate chain",
            ));
        }
    };
    // The callback refuses every passphrase request, so an encrypted key fails
    // at once instead of prompting on the terminal.
    let key: PKey<Private> =
        PKey::private_key_from_pem_callback(&key_pem, |_| Ok(0)).map_err(|_| {
            Problem::new(
                TLS_INVALID,
                key_pointer.clone(),
                "private key file is not an unencrypted PEM private key",
            )
        })?;
    let leaf = &chain[0];
    let now = Asn1Time::days_from_now(0).map_err(|_| internal(&cert_pointer))?;
    // Fails closed: a comparison error is a problem, never a pass.
    match now.compare(leaf.not_after()) {
        Ok(Ordering::Greater) => {
            return Err(Problem::new(
                TLS_INVALID,
                cert_pointer,
                "certificate has expired",
            ));
        }
        Ok(_) => {}
        Err(_) => return Err(internal(&cert_pointer)),
    }
    let matches = leaf
        .public_key()
        .map(|public| public.public_eq(&key))
        .unwrap_or(false);
    if !matches {
        return Err(Problem::new(
            TLS_INVALID,
            key_pointer,
            "private key does not match the certificate",
        ));
    }

    let mut builder = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls())
        .map_err(|_| internal(&cert_pointer))?;
    builder
        .set_certificate(leaf)
        .map_err(|_| invalid_chain(&cert_pointer))?;
    for intermediate in &chain[1..] {
        builder
            .add_extra_chain_cert(intermediate.clone())
            .map_err(|_| invalid_chain(&cert_pointer))?;
    }
    builder
        .set_private_key(&key)
        .and_then(|()| builder.check_private_key())
        .map_err(|_| {
            Problem::new(
                TLS_INVALID,
                key_pointer.clone(),
                "private key does not match the certificate",
            )
        })?;
    let mut settings = TlsSettings::from(builder);
    settings.set_alpn(if http2 { ALPN::H2H1 } else { ALPN::H1 });
    Ok(settings)
}

fn read(path: &str, pointer: &str, what: &str) -> Result<Vec<u8>, Problem> {
    std::fs::read(path).map_err(|error| {
        Problem::new(
            TLS_UNAVAILABLE,
            pointer,
            format!("cannot read {what}: {}", error.kind()),
        )
    })
}

fn invalid_chain(pointer: &str) -> Problem {
    Problem::new(
        TLS_INVALID,
        pointer,
        "certificate chain cannot be used by the TLS library",
    )
}

fn internal(pointer: &str) -> Problem {
    Problem::new(
        TLS_INVALID,
        pointer,
        "the TLS library could not prepare this certificate",
    )
}
