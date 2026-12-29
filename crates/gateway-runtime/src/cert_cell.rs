//! Listener certificates that are served from a cell (E2 spec 9.4, D17 (a)).
//! The acceptor of such a listener has no certificate; Pingora calls
//! `CellAccept::certificate_callback` on every full handshake, which installs
//! whatever the cell holds then. A new certificate therefore reaches the next
//! new connection with no restart; open connections and resumed sessions keep
//! the one they negotiated (resumption skips the callback; accepted).

use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use arc_swap::ArcSwap;
use async_trait::async_trait;
use gateway_config::{
    CaSourceOwned, CompiledConfig, Problem, SECRET_MISSING, SecretBundle, TlsSource,
};
use openssl::asn1::Asn1Time;
use openssl::pkey::{PKey, Private};
use openssl::ssl::{SslContextBuilder, SslMethod};
use openssl::x509::X509;
use pingora::listeners::TlsAccept;
use pingora::protocols::tls::TlsRef;
use pingora::tls::ext;

use crate::client_auth::{TrustBundle, TrustCell};
use crate::tls::{TLS_INVALID, TLS_UNAVAILABLE, invalid_chain, leaf_problem};

/// A parsed, checked certificate chain and its key.
pub struct LeafMaterial {
    pub chain: Vec<X509>,
    key: PKey<Private>,
}

impl LeafMaterial {
    /// The checks a file-based listener gets at startup, on bytes in memory:
    /// a PEM chain, an unencrypted PEM key that matches the leaf, a leaf
    /// that has not expired, and a chain the TLS library can install. The
    /// messages are the ones the file path always had, with `cert_noun` and
    /// `key_noun` as their subject; they never carry the bytes.
    pub fn from_pems(
        certificate_pem: &[u8],
        private_key_pem: &[u8],
        cert_pointer: &str,
        key_pointer: &str,
        cert_noun: &str,
        key_noun: &str,
    ) -> Result<Self, Problem> {
        let chain = match X509::stack_from_pem(certificate_pem) {
            Ok(chain) if !chain.is_empty() => chain,
            _ => {
                return Err(Problem::new(
                    TLS_INVALID,
                    cert_pointer,
                    format!("{cert_noun} is not a PEM certificate chain"),
                ));
            }
        };
        // The callback refuses every passphrase request, so an encrypted key
        // fails at once instead of prompting on the terminal.
        let key: PKey<Private> = PKey::private_key_from_pem_callback(private_key_pem, |_| Ok(0))
            .map_err(|_| {
                Problem::new(
                    TLS_INVALID,
                    key_pointer,
                    format!("{key_noun} is not an unencrypted PEM private key"),
                )
            })?;
        let leaf = &chain[0];
        let now = Asn1Time::days_from_now(0).map_err(|_| leaf_problem(cert_pointer))?;
        // Fails closed: a comparison error is a problem, never a pass.
        match now.compare(leaf.not_after()) {
            Ok(std::cmp::Ordering::Greater) => {
                return Err(Problem::new(
                    TLS_INVALID,
                    cert_pointer,
                    "certificate has expired",
                ));
            }
            Ok(_) => {}
            Err(_) => return Err(leaf_problem(cert_pointer)),
        }
        let mismatch = || {
            Problem::new(
                TLS_INVALID,
                key_pointer,
                "private key does not match the certificate",
            )
        };
        let matches = leaf
            .public_key()
            .map(|public| public.public_eq(&key))
            .unwrap_or(false);
        if !matches {
            return Err(mismatch());
        }
        // Install the whole chain and the key into a throwaway context, the
        // calls the acceptor of a file listener makes at startup. A chain the
        // library cannot use is refused here, at staging; the per-handshake
        // callback then installs material that is known to install.
        let mut probe =
            SslContextBuilder::new(SslMethod::tls()).map_err(|_| leaf_problem(cert_pointer))?;
        probe
            .set_certificate(leaf)
            .map_err(|_| invalid_chain(cert_pointer))?;
        for intermediate in &chain[1..] {
            probe
                .add_extra_chain_cert(intermediate.clone())
                .map_err(|_| invalid_chain(cert_pointer))?;
        }
        probe
            .set_private_key(&key)
            .and_then(|()| probe.check_private_key())
            .map_err(|_| mismatch())?;
        Ok(Self { chain, key })
    }

    /// The leaf of a listener that names its material by reference: the
    /// two secrets are taken from `bundle` (`SECRET_MISSING` at the pointer of
    /// the reference that is not there) and checked as `from_pems` checks
    /// bytes.
    pub(crate) fn from_bundle(
        bundle: &SecretBundle,
        certificate: &str,
        private_key: &str,
        cert_pointer: &str,
        key_pointer: &str,
    ) -> Result<Self, Problem> {
        let missing = |pointer: &str| {
            Problem::new(
                SECRET_MISSING,
                pointer,
                "the secret this reference names is not in the bundle",
            )
        };
        let cert = bundle
            .get(certificate)
            .ok_or_else(|| missing(cert_pointer))?;
        let key = bundle
            .get(private_key)
            .ok_or_else(|| missing(key_pointer))?;
        Self::from_pems(
            cert.value.expose(),
            key.value.expose(),
            cert_pointer,
            key_pointer,
            "the certificate secret",
            "the private key secret",
        )
    }

    /// Expiry of the leaf in Unix seconds.
    pub fn not_after_unix(&self) -> Option<f64> {
        let epoch = Asn1Time::from_unix(0).ok()?;
        let diff = epoch.diff(self.chain[0].not_after()).ok()?;
        Some((i64::from(diff.days) * 86_400 + i64::from(diff.secs)) as f64)
    }

    pub(crate) fn key(&self) -> &PKey<Private> {
        &self.key
    }
}

impl std::fmt::Debug for LeafMaterial {
    // Never prints the key or the certificate: only how long the chain is.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "LeafMaterial({} certificates)", self.chain.len())
    }
}

/// The material a listener serves, replaced as a whole.
pub struct CertCell {
    leaf: ArcSwap<LeafMaterial>,
}

impl CertCell {
    pub fn new(leaf: LeafMaterial) -> Self {
        Self {
            leaf: ArcSwap::from_pointee(leaf),
        }
    }

    pub fn current(&self) -> Arc<LeafMaterial> {
        self.leaf.load_full()
    }

    fn replace(&self, leaf: LeafMaterial) {
        self.leaf.store(Arc::new(leaf));
    }
}

/// Pingora's per-handshake hook for one listener.
pub struct CellAccept {
    cell: Arc<CertCell>,
}

impl CellAccept {
    pub fn new(cell: Arc<CertCell>) -> Self {
        Self { cell }
    }
}

#[async_trait]
impl TlsAccept for CellAccept {
    async fn certificate_callback(&self, ssl: &mut TlsRef) {
        install_leaf(ssl, &self.cell.current());
    }
}

/// Installs a leaf and its chain on one connection. The hook that calls it
/// returns `()`, so it cannot abort a handshake. It does not need to: every
/// leaf in a cell passed `LeafMaterial::from_pems`, which installs the same
/// chain and key into a throwaway context, so these calls do not fail for it.
/// Were one to fail anyway, the handshake is left without a certificate (or,
/// for a failure on an intermediate, with this listener's own leaf and a
/// shorter chain): it fails closed or serves this listener's own material,
/// never another listener's.
pub(crate) fn install_leaf(ssl: &mut TlsRef, leaf: &LeafMaterial) {
    if ext::ssl_use_certificate(ssl, &leaf.chain[0]).is_err()
        || ext::ssl_use_private_key(ssl, leaf.key()).is_err()
    {
        return;
    }
    for intermediate in &leaf.chain[1..] {
        if ext::ssl_add_chain_cert(ssl, intermediate).is_err() {
            return;
        }
    }
}

/// Cells by listener id: one process, one registry (like `serve_gate()`).
/// Beside the certificate cells it holds the trust cells of the listeners
/// with `client_auth` (E2d), which are staged, committed and forgotten
/// together with them.
#[derive(Default)]
pub struct ListenerCerts {
    cells: Mutex<HashMap<String, Arc<CertCell>>>,
    trust: Mutex<HashMap<String, Arc<TrustCell>>>,
}

/// What a first generation registered: certificate cells and trust cells by
/// listener id.
#[derive(Default)]
pub(crate) struct Registrations {
    pub(crate) cells: Vec<(String, Arc<CertCell>)>,
    pub(crate) trust: Vec<(String, Arc<TrustCell>)>,
}

/// Leaves checked and waiting for the generation that uses them to publish.
pub struct Staged<'a> {
    certs: &'a ListenerCerts,
    updates: Vec<(Arc<CertCell>, LeafMaterial)>,
    /// The listeners of the staged configuration that name their material by
    /// reference.
    configured: Vec<String>,
    /// Cells of the configuration being replaced that the staged one has no
    /// listener for.
    gone: Vec<String>,
    /// Trust bundles checked and waiting, and the listeners of the staged
    /// configuration that have `client_auth`.
    trust_updates: Vec<(Arc<TrustCell>, TrustBundle)>,
    trust_configured: Vec<String>,
    trust_gone: Vec<String>,
}

impl std::fmt::Debug for Staged<'_> {
    // Never prints material: only how many listeners are waiting.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "Staged({} listeners)", self.updates.len())
    }
}

impl Staged<'_> {
    /// Names the configuration this one replaces: at the commit, the cells
    /// of its reference listeners that the staged configuration does not have
    /// are forgotten.
    pub fn replacing(mut self, active: &CompiledConfig) -> Self {
        self.gone = reference_listener_ids(&active.listeners)
            .into_iter()
            .filter(|id| !self.configured.contains(id))
            .collect();
        self.trust_gone = client_auth_listener_ids(&active.listeners)
            .into_iter()
            .filter(|id| !self.trust_configured.contains(id))
            .collect();
        self
    }

    /// Swaps every staged leaf in and forgets the cells of listeners the
    /// published configuration no longer has (their key is dropped, and
    /// their expiry leaves the gauge). Called after the snapshot is
    /// published.
    pub fn commit(self) {
        for (cell, leaf) in self.updates {
            cell.replace(leaf);
        }
        for (cell, bundle) in self.trust_updates {
            cell.replace(bundle);
        }
        if !self.gone.is_empty() || !self.trust_gone.is_empty() {
            self.certs.forget(&self.gone, &self.trust_gone);
        }
    }
}

/// The cells a first generation registered, forgotten again unless `keep` is
/// called: a first prepare that fails after its listeners were built must
/// not leave their keys in the registry.
pub struct RegisteredCells<'a> {
    certs: &'a ListenerCerts,
    ids: Vec<String>,
    trust_ids: Vec<String>,
}

impl RegisteredCells<'_> {
    /// The first generation is built; its cells stay.
    pub fn keep(mut self) {
        self.ids.clear();
        self.trust_ids.clear();
    }
}

impl Drop for RegisteredCells<'_> {
    fn drop(&mut self) {
        if !self.ids.is_empty() || !self.trust_ids.is_empty() {
            self.certs.forget(&self.ids, &self.trust_ids);
        }
    }
}

/// The ids of the listeners that name their material by reference.
fn reference_listener_ids(config_listeners: &[gateway_config::CompiledListener]) -> Vec<String> {
    config_listeners
        .iter()
        .filter(|listener| {
            listener
                .tls
                .as_ref()
                .is_some_and(|tls| matches!(tls.source(), Some(TlsSource::Refs { .. })))
        })
        .map(|listener| listener.id.clone())
        .collect()
}

/// The ids of the listeners that have `client_auth`.
fn client_auth_listener_ids(config_listeners: &[gateway_config::CompiledListener]) -> Vec<String> {
    config_listeners
        .iter()
        .filter(|listener| listener.client_auth.is_some())
        .map(|listener| listener.id.clone())
        .collect()
}

/// The trust bundle a listener's `client_auth` names, read now: the file
/// from disk, or the secret from `bundle`. Messages carry no path and no
/// bytes.
pub(crate) fn read_trust(
    index: usize,
    source: &CaSourceOwned,
    bundle: &SecretBundle,
) -> Result<TrustBundle, Problem> {
    match source {
        CaSourceOwned::File(path) => {
            let pointer = format!("/spec/listeners/{index}/client_auth/ca_file");
            let pem = std::fs::read(path).map_err(|error| {
                Problem::new(
                    TLS_UNAVAILABLE,
                    pointer.clone(),
                    format!("cannot read the CA file: {}", error.kind()),
                )
            })?;
            TrustBundle::from_pem(&pem, &pointer, "the CA file")
        }
        CaSourceOwned::Ref(id) => {
            let pointer = format!("/spec/listeners/{index}/client_auth/ca_ref");
            let secret = bundle.get(id).ok_or_else(|| {
                Problem::new(
                    SECRET_MISSING,
                    pointer.clone(),
                    "the secret this reference names is not in the bundle",
                )
            })?;
            TrustBundle::from_pem(secret.value.expose(), &pointer, "the CA secret")
        }
    }
}

impl ListenerCerts {
    fn lock_trust(&self) -> std::sync::MutexGuard<'_, HashMap<String, Arc<TrustCell>>> {
        self.trust.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The trust cell of `listener_id`, if it has `client_auth`.
    pub fn trust_cell(&self, listener_id: &str) -> Option<Arc<TrustCell>> {
        self.lock_trust().get(listener_id).cloned()
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, HashMap<String, Arc<CertCell>>> {
        self.cells.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Registers the cells of a first generation together, after every
    /// listener's settings were built.
    pub(crate) fn install(&self, registrations: Registrations) {
        self.lock().extend(registrations.cells);
        self.lock_trust().extend(registrations.trust);
    }

    /// Removes the certificate cells of `ids` and the trust cells of
    /// `trust_ids`.
    fn forget(&self, ids: &[String], trust_ids: &[String]) {
        self.lock().retain(|id, _| !ids.contains(id));
        self.lock_trust().retain(|id, _| !trust_ids.contains(id));
    }

    /// Forgets the cells of `listeners` when dropped, unless `keep` is
    /// called first. Taken once the cells are registered.
    pub fn registered_for<'a>(
        &'a self,
        listeners: &[gateway_config::CompiledListener],
    ) -> RegisteredCells<'a> {
        RegisteredCells {
            certs: self,
            ids: reference_listener_ids(listeners),
            trust_ids: client_auth_listener_ids(listeners),
        }
    }

    pub fn current(&self, listener_id: &str) -> Option<Arc<LeafMaterial>> {
        self.lock().get(listener_id).map(|cell| cell.current())
    }

    /// Checks the leaf of every listener of `config` that names its material
    /// by reference, against `bundle`, and returns what `commit` will swap.
    /// A listener that was not built by reference at startup cannot change
    /// source without a restart, which the restart check reports first; if it
    /// still gets here it is refused with `RESTART_REQUIRED`.
    pub fn stage(
        &self,
        config: &CompiledConfig,
        bundle: &SecretBundle,
    ) -> Result<Staged<'_>, Vec<Problem>> {
        let cells = self.lock();
        let trust = self.lock_trust();
        let mut updates = Vec::new();
        let mut trust_updates = Vec::new();
        let mut problems = Vec::new();
        for (i, listener) in config.listeners.iter().enumerate() {
            if let Some(auth) = &listener.client_auth {
                match trust.get(&listener.id) {
                    None => problems.push(Problem::new(
                        crate::restart::RESTART_REQUIRED,
                        format!("/spec/listeners/{i}/client_auth"),
                        "adding client_auth to a listener requires a restart",
                    )),
                    Some(cell) => match read_trust(i, &auth.ca, bundle) {
                        Ok(bundle) => trust_updates.push((Arc::clone(cell), bundle)),
                        Err(problem) => problems.push(problem),
                    },
                }
            }
            let Some(TlsSource::Refs {
                certificate,
                private_key,
            }) = listener.tls.as_ref().and_then(|tls| tls.source())
            else {
                continue;
            };
            let cert_pointer = format!("/spec/listeners/{i}/tls/certificate_ref");
            let key_pointer = format!("/spec/listeners/{i}/tls/private_key_ref");
            let Some(cell) = cells.get(&listener.id) else {
                problems.push(Problem::new(
                    crate::restart::RESTART_REQUIRED,
                    format!("/spec/listeners/{i}/tls"),
                    "changing a listener's certificate source requires a restart",
                ));
                continue;
            };
            match LeafMaterial::from_bundle(
                bundle,
                certificate,
                private_key,
                &cert_pointer,
                &key_pointer,
            ) {
                Ok(leaf) => updates.push((Arc::clone(cell), leaf)),
                Err(problem) => problems.push(problem),
            }
        }
        if problems.is_empty() {
            Ok(Staged {
                certs: self,
                updates,
                configured: reference_listener_ids(&config.listeners),
                gone: Vec::new(),
                trust_updates,
                trust_configured: client_auth_listener_ids(&config.listeners),
                trust_gone: Vec::new(),
            })
        } else {
            Err(problems)
        }
    }

    /// `(listener id, Unix seconds)` of each registered leaf, for
    /// `gatewayd_listener_certificate_not_after_seconds`.
    pub fn not_after(&self) -> Vec<(String, f64)> {
        let mut out: Vec<(String, f64)> = self
            .lock()
            .iter()
            .filter_map(|(id, cell)| Some((id.clone(), cell.current().not_after_unix()?)))
            .collect();
        out.sort_by(|a, b| a.0.cmp(&b.0));
        out
    }

    /// `(listener id, certificates, earliest notAfter in Unix seconds,
    /// generation)` of each trust bundle, for the `client_auth` gauges.
    pub fn trust_status(&self) -> Vec<(String, usize, Option<f64>, u64)> {
        let mut out: Vec<_> = self
            .lock_trust()
            .iter()
            .map(|(id, cell)| {
                let bundle = cell.current();
                (
                    id.clone(),
                    bundle.len(),
                    bundle.earliest_not_after_unix(),
                    cell.generation(),
                )
            })
            .collect();
        out.sort_by(|a, b| a.0.cmp(&b.0));
        out
    }
}

static CERTS: std::sync::OnceLock<ListenerCerts> = std::sync::OnceLock::new();

/// The process-wide registry.
pub fn listener_certs() -> &'static ListenerCerts {
    CERTS.get_or_init(ListenerCerts::default)
}

#[cfg(test)]
mod tests {
    use super::*;
    use openssl::ec::{EcGroup, EcKey};
    use openssl::hash::MessageDigest;
    use openssl::nid::Nid;
    use openssl::ssl::{Ssl, SslAcceptor, SslContext, SslVersion};
    use openssl::x509::X509NameBuilder;
    use openssl::x509::extension::BasicConstraints;
    use pingora::protocols::tls::SslStream;
    use pingora::protocols::tls::server::handshake_with_callback;

    /// A certificate for `common_name`, valid for a day: self-signed, or
    /// signed by `issuer`; a CA when `is_ca`.
    fn make(
        common_name: &str,
        issuer: Option<(&X509, &PKey<Private>)>,
        is_ca: bool,
    ) -> (X509, PKey<Private>) {
        let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
        let key = PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap();
        let mut name = X509NameBuilder::new().unwrap();
        name.append_entry_by_text("CN", common_name).unwrap();
        let name = name.build();
        let mut builder = X509::builder().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name).unwrap();
        builder.set_pubkey(&key).unwrap();
        builder
            .set_not_before(&Asn1Time::days_from_now(0).unwrap())
            .unwrap();
        builder
            .set_not_after(&Asn1Time::days_from_now(1).unwrap())
            .unwrap();
        if is_ca {
            builder
                .append_extension(BasicConstraints::new().critical().ca().build().unwrap())
                .unwrap();
        }
        match issuer {
            Some((ca, signer)) => {
                builder.set_issuer_name(ca.subject_name()).unwrap();
                builder.sign(signer, MessageDigest::sha256()).unwrap();
            }
            None => {
                builder.set_issuer_name(&name).unwrap();
                builder.sign(&key, MessageDigest::sha256()).unwrap();
            }
        }
        (builder.build(), key)
    }

    fn material(chain_pem: &[u8], key: &PKey<Private>) -> LeafMaterial {
        LeafMaterial::from_pems(
            chain_pem,
            &key.private_key_to_pem_pkcs8().unwrap(),
            "/c",
            "/k",
            "the certificate secret",
            "the private key secret",
        )
        .unwrap()
    }

    fn leaf(common_name: &str) -> LeafMaterial {
        let (cert, key) = make(common_name, None, false);
        material(&cert.to_pem().unwrap(), &key)
    }

    /// A leaf signed by a CA, as one two-certificate PEM chain.
    fn two_certificate_chain() -> LeafMaterial {
        let (ca, ca_key) = make("ca.test", None, true);
        let (cert, key) = make("leaf.test", Some((&ca, &ca_key)), false);
        let mut pem = cert.to_pem().unwrap();
        pem.extend(ca.to_pem().unwrap());
        material(&pem, &key)
    }

    /// What a client saw in one full handshake.
    #[derive(Debug, PartialEq)]
    struct Seen {
        name: String,
        chain_len: usize,
        version: String,
    }

    /// What the client saw of the server's certificate and of the connection.
    fn describe(ssl: &openssl::ssl::SslRef) -> Option<Seen> {
        let peer = ssl.peer_certificate()?;
        let entry = peer.subject_name().entries().next()?;
        Some(Seen {
            name: entry.data().to_string().ok()?,
            chain_len: ssl.peer_cert_chain()?.len(),
            version: ssl.version_str().to_string(),
        })
    }

    /// One handshake over an in-memory pipe against the cell. `None` when
    /// either side failed. `client_max` caps the client's protocol version.
    async fn seen_by(cell: &Arc<CertCell>, client_max: Option<SslVersion>) -> Option<Seen> {
        let acceptor = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls())
            .unwrap()
            .build();
        let accept = CellAccept::new(Arc::clone(cell));
        let (client, server) = tokio::io::duplex(64 * 1024);
        let (done, finished) = tokio::sync::oneshot::channel::<()>();
        let task = tokio::spawn(async move {
            let mut context = SslContext::builder(SslMethod::tls()).unwrap();
            context.set_max_proto_version(client_max).unwrap();
            let context = context.build();
            let mut stream = SslStream::new(Ssl::new(&context).unwrap(), client).unwrap();
            let seen = match stream.connect().await {
                Ok(()) => describe(stream.ssl()),
                Err(_) => None,
            };
            // A TLS 1.3 client is finished before the server has sent its session tickets: keep the
            // stream (and the pipe) open until the server side is done, or the server's handshake
            // fails with a broken pipe.
            let _ = finished.await;
            drop(stream);
            seen
        });
        let served = handshake_with_callback(&acceptor, server, &accept).await;
        let _ = done.send(());
        let seen = task.await.unwrap();
        served.ok().and(seen)
    }

    async fn served_name(cell: &Arc<CertCell>) -> Option<String> {
        seen_by(cell, None).await.map(|s| s.name)
    }

    #[tokio::test]
    async fn the_cell_serves_what_it_holds_at_each_handshake() {
        let cell = Arc::new(CertCell::new(leaf("one.test")));
        assert_eq!(served_name(&cell).await.as_deref(), Some("one.test"));
        cell.replace(leaf("two.test"));
        assert_eq!(served_name(&cell).await.as_deref(), Some("two.test"));
    }

    #[tokio::test]
    async fn a_two_certificate_chain_is_served_whole() {
        let cell = Arc::new(CertCell::new(two_certificate_chain()));
        let seen = seen_by(&cell, None).await.unwrap();
        assert_eq!(seen.name, "leaf.test");
        assert_eq!(seen.chain_len, 2, "the intermediate must follow the leaf");
    }

    #[tokio::test]
    async fn a_client_that_speaks_tls_12_only_gets_the_cell_certificate_too() {
        let cell = Arc::new(CertCell::new(leaf("one.test")));
        let seen = seen_by(&cell, Some(SslVersion::TLS1_2)).await.unwrap();
        assert_eq!(seen.name, "one.test");
        assert_eq!(seen.version, "TLSv1.2");
    }

    /// Counts how often Pingora asked the cell for its certificate.
    struct Counting {
        inner: CellAccept,
        calls: Arc<std::sync::atomic::AtomicUsize>,
    }

    #[async_trait]
    impl TlsAccept for Counting {
        async fn certificate_callback(&self, ssl: &mut TlsRef) {
            self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            self.inner.certificate_callback(ssl).await;
        }
    }

    /// What one handshake of the resumption test showed.
    struct Round {
        /// The certificate the client holds for the connection.
        name: String,
        /// The server resumed an earlier session.
        resumed: bool,
        /// The ticket the client received, to offer next time.
        session: openssl::ssl::SslSession,
    }

    /// One handshake that offers `session` when given, then a one-byte
    /// exchange so a TLS 1.3 client has read its session ticket.
    async fn round(
        acceptor: &SslAcceptor,
        accept: &Counting,
        context: &SslContext,
        session: Option<&openssl::ssl::SslSession>,
    ) -> Round {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let (client, server) = tokio::io::duplex(64 * 1024);
        let mut ssl = Ssl::new(context).unwrap();
        if let Some(session) = session {
            // SAFETY: the session comes from a context with the same settings.
            unsafe { ssl.set_session(session).unwrap() };
        }
        let task = tokio::spawn(async move {
            let mut stream = SslStream::new(ssl, client).unwrap();
            stream.connect().await.unwrap();
            let mut one = [0_u8; 1];
            stream.read_exact(&mut one).await.unwrap();
            let name = describe(stream.ssl()).unwrap().name;
            let session = stream.ssl().session().unwrap().to_owned();
            // A connection dropped without a close_notify marks its session
            // as not resumable, so close this one properly.
            let _ = stream.shutdown().await;
            (name, session)
        });
        let mut served = handshake_with_callback(acceptor, server, accept)
            .await
            .unwrap();
        let resumed = served.ssl().session_reused();
        served.write_all(b"x").await.unwrap();
        served.flush().await.unwrap();
        let (name, session) = task.await.unwrap();
        let _ = served.shutdown().await;
        Round {
            name,
            resumed,
            session,
        }
    }

    /// Resumption skips the callback: a resumed connection never asks the
    /// cell, so it keeps the certificate of the session it resumed, and only
    /// a full handshake gets a rotated certificate.
    async fn resumption_skips_the_callback(client_max: Option<SslVersion>, version: &str) {
        let cell = Arc::new(CertCell::new(leaf("one.test")));
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let accept = Counting {
            inner: CellAccept::new(Arc::clone(&cell)),
            calls: Arc::clone(&calls),
        };
        let acceptor = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls())
            .unwrap()
            .build();
        let count = || calls.load(std::sync::atomic::Ordering::SeqCst);
        let mut context = SslContext::builder(SslMethod::tls()).unwrap();
        context.set_max_proto_version(client_max).unwrap();
        context.set_session_cache_mode(openssl::ssl::SslSessionCacheMode::CLIENT);
        let context = context.build();

        let first = round(&acceptor, &accept, &context, None).await;
        assert_eq!(
            (first.name.as_str(), first.resumed, count()),
            ("one.test", false, 1),
            "{version}"
        );

        cell.replace(leaf("two.test"));
        let resumed = round(&acceptor, &accept, &context, Some(&first.session)).await;
        assert!(
            resumed.resumed,
            "{version}: the server must resume the session"
        );
        assert_eq!(
            count(),
            1,
            "{version}: a resumed session does not call the callback"
        );
        assert_eq!(
            resumed.name, "one.test",
            "{version}: it keeps the old certificate"
        );

        let fresh = round(&acceptor, &accept, &context, None).await;
        assert_eq!(
            (fresh.name.as_str(), fresh.resumed, count()),
            ("two.test", false, 2),
            "{version}"
        );
    }

    #[tokio::test]
    async fn a_resumed_tls_13_session_does_not_call_the_callback() {
        resumption_skips_the_callback(None, "TLS 1.3").await;
    }

    #[tokio::test]
    async fn a_resumed_tls_12_session_does_not_call_the_callback() {
        resumption_skips_the_callback(Some(SslVersion::TLS1_2), "TLS 1.2").await;
    }

    #[test]
    fn a_bad_pem_message_carries_no_material() {
        let error = match LeafMaterial::from_pems(
            b"not pem BEGIN canary",
            b"canary",
            "/c",
            "/k",
            "the certificate secret",
            "the private key secret",
        ) {
            Ok(_) => panic!("must fail"),
            Err(e) => e,
        };
        assert!(!format!("{error:?}").contains("canary"));
        assert_eq!(
            error.message,
            "the certificate secret is not a PEM certificate chain"
        );
    }

    #[test]
    fn the_file_wording_is_kept_for_files() {
        let (cert, key) = make("one.test", None, false);
        let other = make("two.test", None, false).1;
        let error = match LeafMaterial::from_pems(
            &cert.to_pem().unwrap(),
            &other.private_key_to_pem_pkcs8().unwrap(),
            "/c",
            "/k",
            "certificate file",
            "private key file",
        ) {
            Ok(_) => panic!("must fail"),
            Err(e) => e,
        };
        assert_eq!(error.message, "private key does not match the certificate");
        let error = match LeafMaterial::from_pems(
            b"x",
            &key.private_key_to_pem_pkcs8().unwrap(),
            "/c",
            "/k",
            "certificate file",
            "private key file",
        ) {
            Ok(_) => panic!("must fail"),
            Err(e) => e,
        };
        assert_eq!(
            error.message,
            "certificate file is not a PEM certificate chain"
        );
    }

    #[test]
    fn debug_of_the_material_and_of_a_stage_prints_no_bytes() {
        let leaf = leaf("one.test");
        assert_eq!(format!("{leaf:?}"), "LeafMaterial(1 certificates)");
        assert_eq!(
            format!(
                "{:?}",
                Staged {
                    certs: listener_certs(),
                    updates: Vec::new(),
                    configured: Vec::new(),
                    gone: Vec::new(),
                    trust_updates: Vec::new(),
                    trust_configured: Vec::new(),
                    trust_gone: Vec::new(),
                }
            ),
            "Staged(0 listeners)"
        );
    }
}
