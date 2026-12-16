//! The node identity (spec §3.2): an operator-issued certificate whose single
//! URI SAN `zaaf://node/<node-id>` names the node, its private key, and the
//! CA bundle trusted for the distributor. Re-read at every connection attempt
//! and on SIGHUP; a failed re-read keeps the previous pair.

use std::fs::File;
use std::io::Read;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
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
const CERT: &str = "/identity/certificate_file";
const KEY: &str = "/identity/private_key_file";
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

fn unavailable(pointer: &str) -> impl Fn(std::io::Error) -> IdentityError + '_ {
    move |error| {
        IdentityError::Unavailable(Problem::new(
            IDENTITY_UNAVAILABLE,
            pointer,
            format!("cannot read the file: {}", error.kind()),
        ))
    }
}

/// Reads at most `MAX_PEM_BYTES` from an open file.
fn read_open(file: &File, pointer: &str) -> Result<Vec<u8>, IdentityError> {
    let mut bytes = Vec::new();
    file.take(MAX_PEM_BYTES)
        .read_to_end(&mut bytes)
        .map_err(unavailable(pointer))?;
    Ok(bytes)
}

/// True when `path` (following symlinks) still names the file `file` was
/// opened from.
fn unchanged(path: &Path, file: &File) -> bool {
    match (std::fs::metadata(path), file.metadata()) {
        (Ok(now), Ok(opened)) => now.dev() == opened.dev() && now.ino() == opened.ino(),
        _ => false,
    }
}

/// Reads the certificate and key files as one snapshot: both are opened
/// first, the key's mode is checked on its open descriptor (`fstat`, so a
/// file renamed into place afterwards cannot slip past the check), both are
/// read from those descriptors, and the read is repeated when either path
/// was replaced meanwhile, so the pair never mixes two rotations.
fn read_pair(
    certificate_file: &Path,
    private_key_file: &Path,
) -> Result<(Vec<u8>, Vec<u8>), IdentityError> {
    const ATTEMPTS: usize = 3;
    let mut attempt = 0;
    loop {
        attempt += 1;
        let cert = File::open(certificate_file).map_err(unavailable(CERT))?;
        not_writable_by_others(&cert, CERT)?;
        let key = File::open(private_key_file).map_err(unavailable(KEY))?;
        let mode = key
            .metadata()
            .map_err(unavailable(KEY))?
            .permissions()
            .mode();
        if mode & 0o007 != 0 {
            return Err(invalid(
                KEY,
                "the private key file must not be accessible to every user",
            ));
        }
        let cert_pem = read_open(&cert, CERT)?;
        let key_pem = read_open(&key, KEY)?;
        let stable = unchanged(certificate_file, &cert) && unchanged(private_key_file, &key);
        if stable || attempt == ATTEMPTS {
            return Ok((cert_pem, key_pem));
        }
    }
}

/// C3 (review L4): the certificate and CA files must have no group or
/// world write bit, checked on the open descriptor like the key's mode.
fn not_writable_by_others(file: &File, pointer: &str) -> Result<(), IdentityError> {
    let mode = file
        .metadata()
        .map_err(unavailable(pointer))?
        .permissions()
        .mode();
    if mode & 0o022 != 0 {
        return Err(invalid(
            pointer,
            "the file must not be writable by group or other users",
        ));
    }
    Ok(())
}

/// Parses a PEM private key. Never prompts: an encrypted key makes OpenSSL
/// ask the callback for a passphrase, which refuses at once.
fn parse_key(pem: &[u8]) -> Result<PKey<Private>, IdentityError> {
    let mut asked = false;
    let parsed = PKey::private_key_from_pem_callback(pem, |_| {
        asked = true;
        Ok(0)
    });
    let encrypted = asked || pem.windows(9).any(|w| w == b"ENCRYPTED");
    match parsed {
        Ok(key) if !encrypted => Ok(key),
        _ if encrypted => Err(invalid(KEY, "encrypted private keys are not supported")),
        _ => Err(invalid(KEY, "the file holds no PEM private key")),
    }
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

/// The node id of a certificate (spec §3.2). Every URI SAN whose scheme is
/// `zaaf`, in any case, is a candidate; other SANs are ignored. There must
/// be exactly one candidate, and it must read `zaaf://node/<node-id>`, with
/// the scheme and the host `node` compared case-insensitively (RFC 3986)
/// and the id compared exactly against `^[a-z0-9][a-z0-9-]{0,62}$`, so no
/// case folding or percent-decoding ever changes an id. `ZAAF://NODE/edge-1`
/// is `edge-1`; `zaaf://node/Edge-1`, `zaaf://nodes/x`, `zaaf://node/x/`
/// and a second `zaaf:` URI of any shape make the identity invalid.
pub fn node_id_of(cert: &X509) -> Option<String> {
    let names = cert.subject_alt_names()?;
    let candidates: Vec<&str> = names
        .iter()
        .filter_map(|name| name.uri())
        .filter(|uri| {
            uri.split_once(':')
                .is_some_and(|(scheme, _)| scheme.eq_ignore_ascii_case("zaaf"))
        })
        .collect();
    let [uri] = candidates.as_slice() else {
        return None;
    };
    let id = uri
        .get(..NODE_URI_PREFIX.len())
        .filter(|prefix| prefix.eq_ignore_ascii_case(NODE_URI_PREFIX))
        .map(|_| &uri[NODE_URI_PREFIX.len()..])?;
    valid_node_id(id).then(|| id.to_string())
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
    let (cert_pem, key_pem) = read_pair(certificate_file, private_key_file)?;
    let chain = X509::stack_from_pem(&cert_pem)
        .ok()
        .filter(|c| !c.is_empty())
        .ok_or_else(|| invalid(CERT, "the file holds no PEM certificate"))?;
    let key = parse_key(&key_pem)?;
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
    let file = File::open(ca_file).map_err(unavailable(CA))?;
    not_writable_by_others(&file, CA)?;
    let pem = read_open(&file, CA)?;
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
        // A read-only key from an earlier call cannot be overwritten.
        let _ = std::fs::remove_file(&key_file);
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
            // Near misses: any zaaf URI counts, and it must be canonical.
            vec!["zaaf://nodes/edge-1"],
            vec!["zaaf://node/edge-1/"],
            vec!["zaaf://node//edge-1"],
            vec!["zaaf://node/edge-1?x"],
            vec!["zaaf://node/edge%2d1"],
            vec!["zaaf:node/edge-1"],
            vec!["zaaf://node/Edge-1"],
            vec!["zaaf://node/edge-1", "ZAAF://node/edge-2"],
            vec!["zaaf://node/edge-1", "Zaaf://NODE/edge-1"],
            vec!["zaaf://node/edge-1", "zaaf://other/x"],
            vec!["https://node/edge-1", "zaaf-x://node/edge-1"],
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
        // Scheme and host compare case-insensitively (RFC 3986); the id does not.
        for (uris, id) in [
            (vec!["ZAAF://node/edge-1"], "edge-1"),
            (vec!["Zaaf://NODE/edge-1", "spiffe://x/y"], "edge-1"),
            (vec!["zaaf://node/0-a", "https://zaaf/node"], "0-a"),
        ] {
            let leaf = leaf(&ca, &uris, 2, (0, 1), &key);
            assert_eq!(node_id_of(&leaf).as_deref(), Some(id), "{uris:?}");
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
    fn group_bits_are_allowed_and_every_world_bit_is_refused() {
        let ca = ca();
        let key = key();
        let cert_leaf = leaf(&ca, &["zaaf://node/edge-1"], 3, (0, 1), &key);
        let dir = dir("modes");
        for mode in [0o600, 0o400, 0o640, 0o440, 0o660] {
            let (cert, key_file) = write(&dir, &cert_leaf, &[], &key, mode);
            assert!(load(&cert, &key_file).is_ok(), "{mode:o}");
        }
        for mode in [0o601, 0o602, 0o604, 0o606, 0o607, 0o644] {
            let (cert, key_file) = write(&dir, &cert_leaf, &[], &key, mode);
            assert_eq!(
                code(load(&cert, &key_file)),
                (IDENTITY_INVALID, "/identity/private_key_file".into(), false),
                "{mode:o}"
            );
        }
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// A symlink's own mode is meaningless; the target's mode counts
    /// (Kubernetes mounts secrets through `..data` links).
    #[test]
    fn a_symlinked_key_is_judged_by_its_target() {
        let ca = ca();
        let key = key();
        let cert_leaf = leaf(&ca, &["zaaf://node/edge-1"], 3, (0, 1), &key);
        let dir = dir("symlink");
        let link = dir.join("link.key");
        for (mode, ok) in [(0o600, true), (0o644, false)] {
            let (cert, key_file) = write(&dir, &cert_leaf, &[], &key, mode);
            let _ = std::fs::remove_file(&link);
            std::os::unix::fs::symlink(&key_file, &link).unwrap();
            assert_eq!(load(&cert, &link).is_ok(), ok, "{mode:o}");
        }
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn an_encrypted_key_is_refused_without_a_prompt() {
        let ca = ca();
        let key = key();
        let cert_leaf = leaf(&ca, &["zaaf://node/edge-1"], 3, (0, 1), &key);
        let dir = dir("encrypted");
        let (cert, key_file) = write(&dir, &cert_leaf, &[], &key, 0o600);
        let cipher = openssl::symm::Cipher::aes_256_cbc();
        for pem in [
            key.private_key_to_pem_pkcs8_passphrase(cipher, b"secret")
                .unwrap(),
            key.ec_key()
                .unwrap()
                .private_key_to_pem_passphrase(cipher, b"secret")
                .unwrap(),
        ] {
            std::fs::write(&key_file, pem).unwrap();
            let error = load(&cert, &key_file).expect_err("refused");
            assert_eq!(error.problem().code, IDENTITY_INVALID);
            assert_eq!(error.problem().pointer, "/identity/private_key_file");
            assert_eq!(
                error.problem().message,
                "encrypted private keys are not supported"
            );
        }
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn the_leaf_must_come_first_in_the_chain() {
        let ca = ca();
        let key = key();
        let cert_leaf = leaf(&ca, &["zaaf://node/edge-1"], 3, (0, 1), &key);
        let dir = dir("order");
        let (cert, key_file) = write(&dir, &ca.cert, &[&cert_leaf], &key, 0o600);
        assert_eq!(
            code(load(&cert, &key_file)),
            (IDENTITY_INVALID, "/identity/private_key_file".into(), false)
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// A file renamed over the path after it was opened is noticed, so the
    /// key's mode (checked on the open descriptor) and the certificate and
    /// key bytes all come from the same files.
    #[test]
    fn a_file_replaced_after_opening_is_noticed() {
        let dir = dir("replaced");
        let path = dir.join("node.key");
        std::fs::write(&path, b"old").unwrap();
        let file = std::fs::File::open(&path).unwrap();
        assert!(unchanged(&path, &file));
        let next = dir.join("node.key.new");
        std::fs::write(&next, b"new").unwrap();
        std::fs::rename(&next, &path).unwrap();
        assert!(!unchanged(&path, &file));
        std::fs::remove_file(&path).unwrap();
        assert!(!unchanged(&path, &file));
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

    #[test]
    fn a_certificate_or_ca_file_writable_by_others_is_refused() {
        use std::os::unix::fs::PermissionsExt;
        let ca = ca();
        let key = key();
        let cert_leaf = leaf(&ca, &["zaaf://node/edge-1"], 3, (0, 1), &key);
        let dir = dir("writable");
        let (cert, key_file) = write(&dir, &cert_leaf, &[], &key, 0o600);
        for (mode, ok) in [(0o644, true), (0o640, true), (0o664, false), (0o646, false)] {
            std::fs::set_permissions(&cert, std::fs::Permissions::from_mode(mode)).unwrap();
            let result = load(&cert, &key_file);
            if ok {
                assert!(result.is_ok(), "{mode:o}");
            } else {
                assert_eq!(
                    code(result),
                    (IDENTITY_INVALID, "/identity/certificate_file".into(), false),
                    "{mode:o}"
                );
            }
        }
        let ca_file = dir.join("ca.pem");
        std::fs::write(&ca_file, ca.cert.to_pem().unwrap()).unwrap();
        std::fs::set_permissions(&ca_file, std::fs::Permissions::from_mode(0o664)).unwrap();
        let problem = load_trust(&ca_file).err().unwrap();
        assert_eq!(
            (problem.problem().code, problem.problem().pointer.as_str()),
            (IDENTITY_INVALID, "/identity/ca_file")
        );
        std::fs::remove_dir_all(dir).unwrap();
    }
}
