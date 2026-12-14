//! The node identity (spec §3.2): an operator-issued certificate whose single
//! URI SAN `zaaf://node/<node-id>` names the node, its private key, and the
//! CA bundle trusted for the distributor. Re-read at every connection attempt
//! and on SIGHUP; a failed re-read keeps the previous pair.

use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

use gateway_config::Problem;
use openssl::asn1::{Asn1Time, Asn1TimeRef};
use openssl::pkey::{PKey, Private};
use openssl::x509::X509;

pub const IDENTITY_UNAVAILABLE: &str = "IDENTITY_UNAVAILABLE";
pub const IDENTITY_INVALID: &str = "IDENTITY_INVALID";
pub const IDENTITY_CHANGED: &str = "IDENTITY_CHANGED";
pub const NODE_URI_PREFIX: &str = "zaaf://node/";
/// Largest identity or CA file read.
const MAX_PEM_BYTES: u64 = 1024 * 1024;

#[derive(Debug)]
pub enum IdentityError {
    /// A file cannot be read (exit 3 at startup).
    Unavailable(Problem),
    /// The material is unusable (exit 1 at startup).
    Invalid(Problem),
}

impl IdentityError {
    pub fn problem(&self) -> &Problem {
        match self {
            IdentityError::Unavailable(p) | IdentityError::Invalid(p) => p,
        }
    }
}

/// A loaded certificate chain and key. Never printed: `Debug` shows only
/// the node id and serial.
pub struct Identity {
    pub node_id: String,
    /// Leaf first, then intermediates.
    pub chain: Vec<X509>,
    pub key: PKey<Private>,
    /// Lower-case hex, no leading zeros.
    pub serial: String,
    pub not_before_ms: i64,
    pub not_after_ms: i64,
    pub loaded_at_ms: u64,
}

impl std::fmt::Debug for Identity {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Identity")
            .field("node_id", &self.node_id)
            .field("serial", &self.serial)
            .finish_non_exhaustive()
    }
}

impl Identity {
    /// True when `now_ms` is inside the certificate's validity window.
    pub fn valid_at(&self, now_ms: i64) -> bool {
        self.not_before_ms <= now_ms && now_ms <= self.not_after_ms
    }
}

pub fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn read(path: &Path, pointer: &str) -> Result<Vec<u8>, IdentityError> {
    use std::io::Read;
    let unavailable = |error: std::io::Error| {
        IdentityError::Unavailable(Problem::new(
            IDENTITY_UNAVAILABLE,
            pointer,
            format!("cannot read the file: {}", error.kind()),
        ))
    };
    let mut bytes = Vec::new();
    std::fs::File::open(path)
        .map_err(unavailable)?
        .take(MAX_PEM_BYTES)
        .read_to_end(&mut bytes)
        .map_err(unavailable)?;
    Ok(bytes)
}

fn invalid(pointer: &str, message: &str) -> IdentityError {
    IdentityError::Invalid(Problem::new(IDENTITY_INVALID, pointer, message))
}

fn unix_ms(time: &Asn1TimeRef) -> Result<i64, IdentityError> {
    let epoch = Asn1Time::from_unix(0)
        .map_err(|_| invalid("/identity/certificate_file", "cannot read the validity"))?;
    let diff = epoch
        .diff(time)
        .map_err(|_| invalid("/identity/certificate_file", "cannot read the validity"))?;
    Ok((i64::from(diff.days) * 86_400 + i64::from(diff.secs)) * 1000)
}

/// The node id of a certificate: the path of its single `zaaf://node/` URI
/// SAN, matching `^[a-z0-9][a-z0-9-]{0,62}$`. Other SAN types are ignored.
pub fn node_id_of(cert: &X509) -> Option<String> {
    let names = cert.subject_alt_names()?;
    let ids: Vec<&str> = names
        .iter()
        .filter_map(|name| name.uri())
        .filter_map(|uri| uri.strip_prefix(NODE_URI_PREFIX))
        .collect();
    match ids.as_slice() {
        [id] if valid_node_id(id) => Some((*id).to_string()),
        _ => None,
    }
}

/// `^[a-z0-9][a-z0-9-]{0,62}$`.
pub fn valid_node_id(id: &str) -> bool {
    let bytes = id.as_bytes();
    !bytes.is_empty()
        && bytes.len() <= 63
        && (bytes[0].is_ascii_lowercase() || bytes[0].is_ascii_digit())
        && bytes
            .iter()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || *b == b'-')
}

/// Loads and checks the certificate chain and key: readable files, a key
/// file with no world bits, a parseable chain and key that match, and
/// exactly one valid `zaaf://node/` URI SAN. Validity dates are not checked
/// here (an expired identity is a warning at startup, see `valid_at`).
pub fn load(certificate_file: &Path, private_key_file: &Path) -> Result<Identity, IdentityError> {
    const CERT: &str = "/identity/certificate_file";
    const KEY: &str = "/identity/private_key_file";
    let cert_pem = read(certificate_file, CERT)?;
    let mode = std::fs::metadata(private_key_file)
        .map_err(|e| {
            IdentityError::Unavailable(Problem::new(
                IDENTITY_UNAVAILABLE,
                KEY,
                format!("cannot read the file: {}", e.kind()),
            ))
        })?
        .permissions()
        .mode();
    if mode & 0o007 != 0 {
        return Err(invalid(
            KEY,
            "the private key file must not be accessible to every user",
        ));
    }
    let key_pem = read(private_key_file, KEY)?;
    let chain = X509::stack_from_pem(&cert_pem)
        .ok()
        .filter(|c| !c.is_empty())
        .ok_or_else(|| invalid(CERT, "the file holds no PEM certificate"))?;
    let key = PKey::private_key_from_pem(&key_pem)
        .map_err(|_| invalid(KEY, "the file holds no PEM private key"))?;
    let leaf = &chain[0];
    let matches = leaf
        .public_key()
        .map(|public| public.public_eq(&key))
        .unwrap_or(false);
    if !matches {
        return Err(invalid(
            KEY,
            "the private key does not match the certificate",
        ));
    }
    let node_id = node_id_of(leaf).ok_or_else(|| {
        invalid(
            CERT,
            "the certificate needs exactly one zaaf://node/<node-id> URI SAN",
        )
    })?;
    let serial = leaf
        .serial_number()
        .to_bn()
        .and_then(|bn| bn.to_hex_str().map(|s| s.to_lowercase()))
        .map_err(|_| invalid(CERT, "cannot read the serial number"))?;
    // OpenSSL pads to whole bytes; the distributor writes Python's `format(n, "x")`.
    let serial = match serial.trim_start_matches('0') {
        "" => "0".to_string(),
        trimmed => trimmed.to_string(),
    };
    Ok(Identity {
        node_id,
        not_before_ms: unix_ms(leaf.not_before())?,
        not_after_ms: unix_ms(leaf.not_after())?,
        serial,
        chain,
        key,
        loaded_at_ms: now_ms(),
    })
}

/// Re-reads the files. The new pair must pass every check of `load` and
/// keep the node id loaded at startup (`IDENTITY_CHANGED` otherwise).
pub fn reload(
    current: &Identity,
    certificate_file: &Path,
    private_key_file: &Path,
) -> Result<Identity, IdentityError> {
    let next = load(certificate_file, private_key_file)?;
    if next.node_id != current.node_id {
        return Err(IdentityError::Invalid(Problem::new(
            IDENTITY_CHANGED,
            "/identity/certificate_file",
            "the certificate names another node; changing the node id needs a restart",
        )));
    }
    Ok(next)
}

/// The CA bundle trusted for the distributor's certificate.
pub fn load_trust(ca_file: &Path) -> Result<Vec<X509>, IdentityError> {
    const CA: &str = "/identity/ca_file";
    let pem = read(ca_file, CA)?;
    X509::stack_from_pem(&pem)
        .ok()
        .filter(|c| !c.is_empty())
        .ok_or_else(|| invalid(CA, "the file holds no PEM certificate"))
}

#[cfg(test)]
pub(crate) mod testpki {
    //! Throwaway certificates for unit tests, written to a temp directory.
    use std::path::{Path, PathBuf};

    use openssl::asn1::Asn1Time;
    use openssl::bn::BigNum;
    use openssl::ec::{EcGroup, EcKey};
    use openssl::hash::MessageDigest;
    use openssl::nid::Nid;
    use openssl::pkey::{PKey, Private};
    use openssl::x509::extension::{BasicConstraints, SubjectAlternativeName};
    use openssl::x509::{X509, X509NameBuilder};

    pub fn key() -> PKey<Private> {
        let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
        PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap()
    }

    pub struct Ca {
        pub cert: X509,
        pub key: PKey<Private>,
    }

    fn name(cn: &str) -> openssl::x509::X509Name {
        let mut builder = X509NameBuilder::new().unwrap();
        builder.append_entry_by_text("CN", cn).unwrap();
        builder.build()
    }

    pub fn ca() -> Ca {
        ca_named("unit CA")
    }

    /// A self-signed CA with its own subject, so two CAs never share a name.
    pub fn ca_named(cn: &str) -> Ca {
        let key = key();
        let mut builder = X509::builder().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name(cn)).unwrap();
        builder.set_issuer_name(&name(cn)).unwrap();
        builder.set_pubkey(&key).unwrap();
        builder
            .set_serial_number(&BigNum::from_u32(1).unwrap().to_asn1_integer().unwrap())
            .unwrap();
        builder
            .set_not_before(&Asn1Time::days_from_now(0).unwrap())
            .unwrap();
        builder
            .set_not_after(&Asn1Time::days_from_now(2).unwrap())
            .unwrap();
        builder
            .append_extension(BasicConstraints::new().critical().ca().build().unwrap())
            .unwrap();
        builder.sign(&key, MessageDigest::sha256()).unwrap();
        Ca {
            cert: builder.build(),
            key,
        }
    }

    /// A leaf with the given URI SANs (and one DNS SAN), serial and validity in days.
    pub fn leaf(
        ca: &Ca,
        uris: &[&str],
        serial: u32,
        days: (u32, u32),
        key: &PKey<Private>,
    ) -> X509 {
        let mut builder = X509::builder().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name("node")).unwrap();
        builder.set_issuer_name(ca.cert.subject_name()).unwrap();
        builder.set_pubkey(key).unwrap();
        builder
            .set_serial_number(&BigNum::from_u32(serial).unwrap().to_asn1_integer().unwrap())
            .unwrap();
        builder
            .set_not_before(&Asn1Time::days_from_now(days.0).unwrap())
            .unwrap();
        builder
            .set_not_after(&Asn1Time::days_from_now(days.1).unwrap())
            .unwrap();
        let mut san = SubjectAlternativeName::new();
        san.dns("node.example");
        for uri in uris {
            san.uri(uri);
        }
        let ctx = builder.x509v3_context(Some(&ca.cert), None);
        let ext = san.build(&ctx).unwrap();
        builder.append_extension(ext).unwrap();
        builder.sign(&ca.key, MessageDigest::sha256()).unwrap();
        builder.build()
    }

    /// A server leaf for DNS name `dns` and IP `ip`, valid from
    /// `not_before` to `not_after` (Unix seconds).
    pub fn server_leaf(
        ca: &Ca,
        dns: &str,
        ip: &str,
        validity: (i64, i64),
        key: &PKey<Private>,
    ) -> X509 {
        let mut builder = X509::builder().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name(dns)).unwrap();
        builder.set_issuer_name(ca.cert.subject_name()).unwrap();
        builder.set_pubkey(key).unwrap();
        builder
            .set_serial_number(&BigNum::from_u32(9).unwrap().to_asn1_integer().unwrap())
            .unwrap();
        builder
            .set_not_before(&Asn1Time::from_unix(validity.0).unwrap())
            .unwrap();
        builder
            .set_not_after(&Asn1Time::from_unix(validity.1).unwrap())
            .unwrap();
        let mut san = SubjectAlternativeName::new();
        san.dns(dns);
        san.ip(ip);
        let ctx = builder.x509v3_context(Some(&ca.cert), None);
        let ext = san.build(&ctx).unwrap();
        builder.append_extension(ext).unwrap();
        builder.sign(&ca.key, MessageDigest::sha256()).unwrap();
        builder.build()
    }

    pub fn dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "zaaf-identity-{label}-{}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    /// Writes `cert` (plus `extra` intermediates) and `key` with mode `mode`.
    pub fn write(
        dir: &Path,
        cert: &X509,
        extra: &[&X509],
        key: &PKey<Private>,
        mode: u32,
    ) -> (PathBuf, PathBuf) {
        use std::os::unix::fs::PermissionsExt;
        let cert_file = dir.join("node.crt");
        let key_file = dir.join("node.key");
        let mut pem = cert.to_pem().unwrap();
        for c in extra {
            pem.extend(c.to_pem().unwrap());
        }
        std::fs::write(&cert_file, pem).unwrap();
        std::fs::write(&key_file, key.private_key_to_pem_pkcs8().unwrap()).unwrap();
        std::fs::set_permissions(&key_file, std::fs::Permissions::from_mode(mode)).unwrap();
        (cert_file, key_file)
    }
}

#[cfg(test)]
mod tests {
    use super::testpki::*;
    use super::*;

    fn code(result: Result<Identity, IdentityError>) -> (&'static str, String, bool) {
        let error = result.expect_err("an error");
        let unavailable = matches!(error, IdentityError::Unavailable(_));
        let p = error.problem().clone();
        (p.code, p.pointer, unavailable)
    }

    #[test]
    fn a_valid_identity_loads_with_id_serial_and_validity() {
        let ca = ca();
        let key = key();
        let leaf = leaf(
            &ca,
            &["zaaf://node/edge-1", "spiffe://other/x"],
            0x1f2e,
            (0, 1),
            &key,
        );
        let dir = dir("valid");
        let (cert, key_file) = write(&dir, &leaf, &[&ca.cert], &key, 0o600);
        let identity = load(&cert, &key_file).unwrap();
        assert_eq!(identity.node_id, "edge-1");
        assert_eq!(identity.serial, "1f2e");
        assert_eq!(identity.chain.len(), 2);
        assert!(identity.valid_at(now_ms() as i64));
        assert!(!identity.valid_at(identity.not_after_ms + 1));
        assert!(!format!("{identity:?}").contains("BEGIN"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn san_rules_need_exactly_one_valid_node_uri() {
        let ca = ca();
        let key = key();
        for uris in [
            vec![],
            vec!["zaaf://node/a", "zaaf://node/b"],
            vec!["zaaf://node/Upper"],
            vec!["zaaf://node/-dash"],
            vec!["zaaf://node/"],
        ] {
            let dir = dir("san");
            let (cert, key_file) =
                write(&dir, &leaf(&ca, &uris, 2, (0, 1), &key), &[], &key, 0o600);
            assert_eq!(
                code(load(&cert, &key_file)),
                (IDENTITY_INVALID, "/identity/certificate_file".into(), false),
                "{uris:?}"
            );
            std::fs::remove_dir_all(dir).unwrap();
        }
        assert!(valid_node_id("a"));
        assert!(valid_node_id(&"a".repeat(63)));
        assert!(!valid_node_id(&"a".repeat(64)));
    }

    #[test]
    fn a_world_accessible_key_a_wrong_key_and_missing_files_are_refused() {
        let ca = ca();
        let key = key();
        let cert_leaf = leaf(&ca, &["zaaf://node/edge-1"], 3, (0, 1), &key);
        let dir = dir("keys");
        let (cert, key_file) = write(&dir, &cert_leaf, &[], &key, 0o604);
        assert_eq!(code(load(&cert, &key_file)).0, IDENTITY_INVALID);
        let (cert, key_file) = write(&dir, &cert_leaf, &[], &super::testpki::key(), 0o600);
        assert_eq!(
            code(load(&cert, &key_file)),
            (IDENTITY_INVALID, "/identity/private_key_file".into(), false)
        );
        assert_eq!(
            code(load(&dir.join("none.crt"), &key_file)),
            (
                IDENTITY_UNAVAILABLE,
                "/identity/certificate_file".into(),
                true
            )
        );
        std::fs::write(&cert, b"not pem").unwrap();
        assert_eq!(code(load(&cert, &key_file)).0, IDENTITY_INVALID);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn an_expired_identity_loads_but_is_not_valid_now() {
        let ca = ca();
        let key = key();
        let dir = dir("future");
        let (cert, key_file) = write(
            &dir,
            &leaf(&ca, &["zaaf://node/edge-1"], 4, (1, 2), &key),
            &[],
            &key,
            0o400,
        );
        let identity = load(&cert, &key_file).unwrap();
        assert!(!identity.valid_at(now_ms() as i64));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn reload_keeps_the_node_id() {
        let ca = ca();
        let key = key();
        let dir = dir("reload");
        let (cert, key_file) = write(
            &dir,
            &leaf(&ca, &["zaaf://node/edge-1"], 5, (0, 1), &key),
            &[],
            &key,
            0o600,
        );
        let first = load(&cert, &key_file).unwrap();
        write(
            &dir,
            &leaf(&ca, &["zaaf://node/edge-1"], 6, (0, 1), &key),
            &[],
            &key,
            0o600,
        );
        assert_eq!(reload(&first, &cert, &key_file).unwrap().serial, "6");
        write(
            &dir,
            &leaf(&ca, &["zaaf://node/edge-2"], 7, (0, 1), &key),
            &[],
            &key,
            0o600,
        );
        assert_eq!(code(reload(&first, &cert, &key_file)).0, IDENTITY_CHANGED);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn trust_bundles_must_hold_a_certificate() {
        let dir = dir("trust");
        let ca_file = dir.join("ca.pem");
        std::fs::write(&ca_file, ca().cert.to_pem().unwrap()).unwrap();
        assert_eq!(load_trust(&ca_file).unwrap().len(), 1);
        std::fs::write(&ca_file, b"").unwrap();
        assert_eq!(
            load_trust(&ca_file).err().unwrap().problem().pointer,
            "/identity/ca_file"
        );
        std::fs::remove_dir_all(dir).unwrap();
    }
}
