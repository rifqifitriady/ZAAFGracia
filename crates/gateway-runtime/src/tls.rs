//! TLS material for `serve`: listener certificates and keys, and upstream CA
//! bundles. Everything is read once at startup; nothing here runs on the
//! request path. Messages never contain file paths, file contents or key
//! material.

use std::sync::Arc;

use gateway_config::{
    CompiledBackend, CompiledListener, ListenerTls, Problem, SecretBundle, TlsSource, wipe,
};
use openssl::asn1::Asn1Time;
use openssl::ssl::{SslAcceptor, SslMethod};
use openssl::x509::X509;
use pingora::listeners::tls::TlsSettings;
use pingora::protocols::ALPN;
use pingora::protocols::tls::CaType;

use crate::cert_cell::{
    CellAccept, CertCell, LeafMaterial, ListenerCerts, Registrations, listener_certs,
};
use crate::client_auth::{ClientAuthAccept, TrustCell, harden};

/// A TLS file is missing or cannot be read. `serve` exits 3.
pub const TLS_UNAVAILABLE: &str = "TLS_UNAVAILABLE";
/// A TLS file was read but cannot be used (bad PEM, key does not match the
/// certificate, certificate expired). `serve` exits 1.
pub const TLS_INVALID: &str = "TLS_INVALID";

/// Trusted CA certificates for one upstream, shared with every peer.
pub type CaBundle = Arc<CaType>;

/// Builds the TLS settings of every HTTPS listener from files only
/// (standalone), in listener order (`None` for plaintext listeners). ALPN
/// offers `h2` and `http/1.1` when the listener has `http2: true`, otherwise
/// only `http/1.1`.
pub fn listener_tls(listeners: &[CompiledListener]) -> Result<Vec<Option<TlsSettings>>, Problem> {
    listener_tls_with(listeners, &SecretBundle::empty(), listener_certs())
}

/// The same, and a listener that names its material by reference takes it
/// from `bundle`, registers a certificate cell in `certs` and gets settings
/// whose acceptor has no certificate: the cell supplies it per handshake.
pub fn listener_tls_with(
    listeners: &[CompiledListener],
    bundle: &SecretBundle,
    certs: &ListenerCerts,
) -> Result<Vec<Option<TlsSettings>>, Problem> {
    // The cells are registered only once every listener was built: a failure
    // on a later listener leaves nothing behind.
    let mut registrations = Registrations::default();
    let settings = listeners
        .iter()
        .enumerate()
        .map(|(i, listener)| match &listener.tls {
            Some(tls) => listener_settings(i, listener, tls, bundle, &mut registrations).map(Some),
            None => Ok(None),
        })
        .collect::<Result<Vec<_>, Problem>>()?;
    certs.install(registrations);
    Ok(settings)
}

/// `(listener id, Unix seconds)` of each HTTPS listener's leaf certificate
/// expiry, for `gatewayd_listener_certificate_not_after_seconds` (C3
/// §10.6). Listener TLS changes need a restart, so the first generation's
/// files are the active ones for the life of the process. A file that
/// cannot be read or parsed is left out (prepare already refused it).
pub fn listener_certificate_not_after(listeners: &[CompiledListener]) -> Vec<(String, f64)> {
    let epoch = match Asn1Time::from_unix(0) {
        Ok(epoch) => epoch,
        Err(_) => return Vec::new(),
    };
    listeners
        .iter()
        .filter_map(|listener| {
            let tls = listener.tls.as_ref()?;
            let Some(TlsSource::Files { certificate, .. }) = tls.source() else {
                return None;
            };
            let pem = std::fs::read(certificate).ok()?;
            let leaf = X509::stack_from_pem(&pem).ok()?.into_iter().next()?;
            let diff = epoch.diff(leaf.not_after()).ok()?;
            let seconds = i64::from(diff.days) * 86_400 + i64::from(diff.secs);
            Some((listener.id.clone(), seconds as f64))
        })
        .collect()
}

/// Reads one PEM CA bundle (the `ca_file` of an `introspection` policy).
/// `pointer` names the field in the problem; the path and the contents are never
/// echoed.
pub fn read_ca_bundle(path: &str, pointer: &str) -> Result<CaBundle, Problem> {
    let pem = read(path, pointer, "CA file")?;
    match X509::stack_from_pem(&pem) {
        Ok(certs) if !certs.is_empty() => Ok(Arc::new(certs.into_boxed_slice())),
        _ => Err(Problem::new(
            TLS_INVALID,
            pointer,
            "CA file is not a PEM certificate bundle",
        )),
    }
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
            read_ca_bundle(ca_file, &format!("/spec/backends/{i}/tls/ca_file")).map(Some)
        })
        .collect()
}

fn listener_settings(
    index: usize,
    listener: &CompiledListener,
    tls: &ListenerTls,
    bundle: &SecretBundle,
    registrations: &mut Registrations,
) -> Result<TlsSettings, Problem> {
    let alpn = if listener.http2 { ALPN::H2H1 } else { ALPN::H1 };
    match tls.source() {
        Some(TlsSource::Files {
            certificate,
            private_key,
        }) => {
            let cert_pointer = format!("/spec/listeners/{index}/tls/certificate_file");
            let key_pointer = format!("/spec/listeners/{index}/tls/private_key_file");
            let cert_pem = read(certificate, &cert_pointer, "certificate file")?;
            let mut key_pem = read(private_key, &key_pointer, "private key file")?;
            let leaf = LeafMaterial::from_pems(
                &cert_pem,
                &key_pem,
                &cert_pointer,
                &key_pointer,
                "certificate file",
                "private key file",
            );
            // The key bytes were only needed to parse the key.
            wipe(&mut key_pem);
            let leaf = leaf?;
            // A listener with `client_auth` takes its trust bundle per
            // handshake, so its settings carry the callback; the certificate
            // is still the acceptor's own.
            let trust = client_auth_cell(index, listener, bundle, registrations)?;
            let mut settings = match &trust {
                Some(cell) => TlsSettings::with_callbacks(Box::new(ClientAuthAccept::new(
                    Arc::clone(cell),
                    None,
                )))
                .map_err(|_| leaf_problem(&cert_pointer))?,
                None => TlsSettings::from(
                    SslAcceptor::mozilla_intermediate_v5(SslMethod::tls())
                        .map_err(|_| leaf_problem(&cert_pointer))?,
                ),
            };
            settings
                .set_certificate(&leaf.chain[0])
                .map_err(|_| invalid_chain(&cert_pointer))?;
            for intermediate in &leaf.chain[1..] {
                settings
                    .add_extra_chain_cert(intermediate.clone())
                    .map_err(|_| invalid_chain(&cert_pointer))?;
            }
            settings
                .set_private_key(leaf.key())
                .and_then(|()| settings.check_private_key())
                .map_err(|_| {
                    Problem::new(
                        TLS_INVALID,
                        key_pointer.clone(),
                        "private key does not match the certificate",
                    )
                })?;
            apply_client_auth(&mut settings, listener, index)?;
            settings.set_alpn(alpn);
            Ok(settings)
        }
        Some(TlsSource::Refs {
            certificate,
            private_key,
        }) => {
            let cert_pointer = format!("/spec/listeners/{index}/tls/certificate_ref");
            let key_pointer = format!("/spec/listeners/{index}/tls/private_key_ref");
            let leaf = LeafMaterial::from_bundle(
                bundle,
                certificate,
                private_key,
                &cert_pointer,
                &key_pointer,
            )?;
            let cell = Arc::new(CertCell::new(leaf));
            registrations
                .cells
                .push((listener.id.clone(), Arc::clone(&cell)));
            let accept: Box<dyn pingora::listeners::TlsAccept + Send + Sync> =
                match client_auth_cell(index, listener, bundle, registrations)? {
                    Some(trust) => Box::new(ClientAuthAccept::new(trust, Some(cell))),
                    None => Box::new(CellAccept::new(cell)),
                };
            let mut settings =
                TlsSettings::with_callbacks(accept).map_err(|_| leaf_problem(&cert_pointer))?;
            apply_client_auth(&mut settings, listener, index)?;
            settings.set_alpn(alpn);
            Ok(settings)
        }
        None => Err(leaf_problem(&format!("/spec/listeners/{index}/tls"))),
    }
}

/// The trust cell of a listener with `client_auth`, registered with the
/// others; `None` for a listener without it.
fn client_auth_cell(
    index: usize,
    listener: &CompiledListener,
    bundle: &SecretBundle,
    registrations: &mut Registrations,
) -> Result<Option<Arc<TrustCell>>, Problem> {
    let Some(auth) = &listener.client_auth else {
        return Ok(None);
    };
    let trust = crate::cert_cell::read_trust(index, &auth.ca, bundle)?;
    let cell = Arc::new(TrustCell::new(trust));
    registrations
        .trust
        .push((listener.id.clone(), Arc::clone(&cell)));
    Ok(Some(cell))
}

/// The acceptor settings of `client_auth` (mode, depth, no resumption).
fn apply_client_auth(
    settings: &mut TlsSettings,
    listener: &CompiledListener,
    index: usize,
) -> Result<(), Problem> {
    let Some(auth) = &listener.client_auth else {
        return Ok(());
    };
    harden(settings, auth.mode, auth.max_chain_depth)
        .map_err(|_| leaf_problem(&format!("/spec/listeners/{index}/client_auth")))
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

pub(crate) fn invalid_chain(pointer: &str) -> Problem {
    Problem::new(
        TLS_INVALID,
        pointer,
        "certificate chain cannot be used by the TLS library",
    )
}

pub(crate) fn leaf_problem(pointer: &str) -> Problem {
    Problem::new(
        TLS_INVALID,
        pointer,
        "the TLS library could not prepare this certificate",
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::ListenerProtocol;
    use openssl::ec::{EcGroup, EcKey};
    use openssl::hash::MessageDigest;
    use openssl::nid::Nid;
    use openssl::pkey::PKey;
    use openssl::x509::{X509Builder, X509NameBuilder};

    /// A self-signed certificate valid until `not_after` (Unix seconds).
    fn certificate(not_after: i64) -> Vec<u8> {
        let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
        let key = PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap();
        let mut name = X509NameBuilder::new().unwrap();
        name.append_entry_by_text("CN", "listener.test").unwrap();
        let name = name.build();
        let mut builder = X509Builder::new().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name).unwrap();
        builder.set_issuer_name(&name).unwrap();
        builder.set_pubkey(&key).unwrap();
        builder
            .set_not_before(&Asn1Time::from_unix(not_after - 86_400).unwrap())
            .unwrap();
        builder
            .set_not_after(&Asn1Time::from_unix(not_after).unwrap())
            .unwrap();
        builder.sign(&key, MessageDigest::sha256()).unwrap();
        builder.build().to_pem().unwrap()
    }

    fn listener(id: &str, certificate_file: Option<String>) -> CompiledListener {
        CompiledListener {
            id: id.into(),
            address: "127.0.0.1:8443".parse().unwrap(),
            protocol: if certificate_file.is_some() {
                ListenerProtocol::Https
            } else {
                ListenerProtocol::Http
            },
            http2: false,
            tls: certificate_file.map(|certificate_file| ListenerTls {
                certificate_file: Some(certificate_file),
                private_key_file: Some("/unused.key".into()),
                certificate_ref: None,
                private_key_ref: None,
            }),
            client_ip: None,
            client_auth: None,
        }
    }

    #[test]
    fn certificate_expiry_is_read_per_https_listener() {
        let dir = std::env::temp_dir().join(format!("zaaf-tls-not-after-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let file = dir.join("leaf.pem");
        std::fs::write(&file, certificate(2_000_000_000)).unwrap();
        let listeners = [
            listener("plain", None),
            listener("https", Some(file.to_string_lossy().into_owned())),
            listener(
                "missing",
                Some(dir.join("none.pem").to_string_lossy().into_owned()),
            ),
        ];
        assert_eq!(
            listener_certificate_not_after(&listeners),
            [("https".to_string(), 2_000_000_000.0)]
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_ca_bundle_is_read_whole_and_a_bad_file_names_the_field_and_never_the_path() {
        let dir = std::env::temp_dir().join(format!("zaaf-tls-ca-bundle-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let good = dir.join("ca.pem");
        let mut pem = certificate(2_000_000_000);
        pem.extend(certificate(2_000_000_000));
        std::fs::write(&good, pem).unwrap();
        let bundle = read_ca_bundle(good.to_str().unwrap(), "/spec/policies/3/ca_file").unwrap();
        assert_eq!(bundle.len(), 2);

        let missing = dir.join("none-secret-name.pem");
        let problem = read_ca_bundle(missing.to_str().unwrap(), "/spec/policies/3/ca_file")
            .err()
            .unwrap();
        assert_eq!(problem.code, TLS_UNAVAILABLE);
        assert_eq!(problem.pointer, "/spec/policies/3/ca_file");
        assert!(!problem.message.contains("none-secret-name"));

        let junk = dir.join("junk.pem");
        std::fs::write(&junk, b"not a certificate").unwrap();
        let problem = read_ca_bundle(junk.to_str().unwrap(), "/spec/policies/3/ca_file")
            .err()
            .unwrap();
        assert_eq!(problem.code, TLS_INVALID);
        assert_eq!(problem.pointer, "/spec/policies/3/ca_file");
        std::fs::remove_dir_all(dir).unwrap();
    }
}
