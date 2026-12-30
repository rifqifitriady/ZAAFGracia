//! Secret material in memory (E2 spec 9.4). A value lives in one `Secret`:
//! no `Clone`, no `Serialize`, no `Display`, a `Debug` that prints nothing
//! of the bytes, and the bytes are overwritten when the value is dropped.
//!
//! The wipe is `zeroize`, which writes with volatile stores so the optimiser
//! cannot remove them. It does not reach copies the process made elsewhere
//! (the receive buffer of the stream, a core dump); the hardening in the
//! deployment notes covers those.

use std::collections::BTreeMap;
use std::fmt;

#[cfg(test)]
thread_local! {
    /// Bytes `wipe` has overwritten on this thread. A test reads it to see that dropping a value calls
    /// `wipe` (no allocator hook, no read after free).
    static WIPED: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

pub const MAX_SECRET_BYTES: usize = 1_048_576;
pub const MAX_SECRETS: usize = 64;
pub const MAX_SECRET_TOTAL_BYTES: usize = 3_145_728;

/// NACK codes of the checks that need the parsed document or the node's own
/// state (spec 9.3). Defined here so the runtime, the client and the node
/// use one spelling; `gateway_distribution::envelope` re-exports them.
pub const SECRET_MISSING: &str = "SECRET_MISSING";
pub const SECRET_UNREFERENCED: &str = "SECRET_UNREFERENCED";
pub const SECRET_REUSED: &str = "SECRET_REUSED";

/// `^[a-z][a-z0-9-]{0,62}$`.
pub fn is_secret_id(text: &str) -> bool {
    let bytes = text.as_bytes();
    (1..=63).contains(&bytes.len())
        && bytes[0].is_ascii_lowercase()
        && bytes[1..]
            .iter()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || *b == b'-')
}

/// Overwrites `bytes` with zeros in a way the compiler may not drop.
pub fn wipe(bytes: &mut [u8]) {
    zeroize::Zeroize::zeroize(bytes);
    #[cfg(test)]
    WIPED.with(|wiped| wiped.set(wiped.get() + bytes.len()));
}

/// Bytes of a secret value. Wiped on drop.
pub struct Secret {
    bytes: Vec<u8>,
}

impl Secret {
    pub fn new(bytes: Vec<u8>) -> Self {
        Self { bytes }
    }

    pub fn expose(&self) -> &[u8] {
        &self.bytes
    }

    pub fn len(&self) -> usize {
        self.bytes.len()
    }

    pub fn is_empty(&self) -> bool {
        self.bytes.is_empty()
    }
}

impl Drop for Secret {
    fn drop(&mut self) {
        wipe_buffer(&mut self.bytes);
    }
}

/// Wipes the used bytes of the buffer and then everything the allocation holds beyond them (a
/// vector that was truncated or built with spare room keeps earlier content there).
fn wipe_buffer(bytes: &mut Vec<u8>) {
    wipe(bytes);
    zeroize::Zeroize::zeroize(bytes);
}

impl fmt::Debug for Secret {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "Secret([redacted; {} bytes])", self.bytes.len())
    }
}

/// One verified secret of a bundle.
pub struct SecretEntry {
    pub id: String,
    pub version: String,
    pub media_type: String,
    pub sha256: [u8; 32],
    pub value: Secret,
}

impl fmt::Debug for SecretEntry {
    // No part of the digest is printed: for a short value even a prefix of it would confirm a guess.
    // The value prints through `Secret`'s own redaction (its length only).
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("SecretEntry")
            .field("id", &self.id)
            .field("version", &self.version)
            .field("media_type", &self.media_type)
            .field("value", &self.value)
            .finish()
    }
}

/// Two entries with one id.
#[derive(Debug, PartialEq, Eq)]
pub struct DuplicateSecret(pub String);

/// The secrets of one snapshot, by id. At most one version per id.
#[derive(Debug, Default)]
pub struct SecretBundle {
    entries: BTreeMap<String, SecretEntry>,
}

impl SecretBundle {
    pub fn empty() -> Self {
        Self::default()
    }

    pub fn from_entries(entries: Vec<SecretEntry>) -> Result<Self, DuplicateSecret> {
        let mut map = BTreeMap::new();
        for entry in entries {
            let id = entry.id.clone();
            if map.insert(id.clone(), entry).is_some() {
                return Err(DuplicateSecret(id));
            }
        }
        Ok(Self { entries: map })
    }

    pub fn get(&self, id: &str) -> Option<&SecretEntry> {
        self.entries.get(id)
    }

    /// Entries sorted by id.
    pub fn iter(&self) -> impl Iterator<Item = &SecretEntry> {
        self.entries.values()
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    pub fn total_bytes(&self) -> usize {
        self.entries.values().map(|e| e.value.len()).sum()
    }
}

/// Checks a compiled configuration against its bundle: every reference names a
/// bundled secret, and every bundled secret is named by a reference
/// (spec 9.3, `SECRET_MISSING` and `SECRET_UNREFERENCED`). The references are
/// the certificate and key of a listener, the CA of its `client_auth`, and the
/// client credentials of an `introspection` policy.
pub fn check_refs(config: &crate::CompiledConfig, bundle: &SecretBundle) -> Vec<crate::Problem> {
    let mut problems = Vec::new();
    let mut referenced = std::collections::BTreeSet::new();
    for (i, listener) in config.listeners.iter().enumerate() {
        if let Some(crate::TlsSource::Refs {
            certificate,
            private_key,
        }) = listener.tls.as_ref().and_then(|tls| tls.source())
        {
            for (name, id) in [
                ("certificate_ref", certificate),
                ("private_key_ref", private_key),
            ] {
                referenced.insert(id.to_string());
                if bundle.get(id).is_none() {
                    problems.push(crate::Problem::new(
                        SECRET_MISSING,
                        format!("/spec/listeners/{i}/tls/{name}"),
                        "the secret this reference names is not in the bundle",
                    ));
                }
            }
        }
        // The trust bundle of a listener's `client_auth` is a reference of its
        // own, whatever the source of the listener's certificate is.
        if let Some(crate::CaSourceOwned::Ref(id)) =
            listener.client_auth.as_ref().map(|auth| &auth.ca)
        {
            referenced.insert(id.to_string());
            if bundle.get(id).is_none() {
                problems.push(crate::Problem::new(
                    SECRET_MISSING,
                    format!("/spec/listeners/{i}/client_auth/ca_ref"),
                    "the secret this reference names is not in the bundle",
                ));
            }
        }
    }
    // The client credentials of an introspection policy are secret references too.
    for (i, policy) in config.native.spec.policies.iter().enumerate() {
        let crate::Policy::Introspection(introspection) = policy else {
            continue;
        };
        for (name, id) in introspection.secret_refs() {
            referenced.insert(id.to_string());
            if bundle.get(id).is_none() {
                problems.push(crate::Problem::new(
                    SECRET_MISSING,
                    format!("/spec/policies/{i}/client_auth/{name}"),
                    "the secret this reference names is not in the bundle",
                ));
            }
        }
    }
    for entry in bundle.iter() {
        if !referenced.contains(&entry.id) {
            problems.push(crate::Problem::new(
                SECRET_UNREFERENCED,
                format!("/secrets/{}", entry.id),
                "no reference names this secret",
            ));
        }
    }
    problems
}

#[cfg(test)]
mod tests {
    use super::*;

    fn entry(id: &str, value: &[u8]) -> SecretEntry {
        SecretEntry {
            id: id.into(),
            version: "1".into(),
            media_type: "application/octet-stream".into(),
            sha256: [0; 32],
            value: Secret::new(value.to_vec()),
        }
    }

    #[test]
    fn ids_follow_the_grammar() {
        for good in ["a", "listener-cert", "s-0123456789abcdef01234567-crt"] {
            assert!(is_secret_id(good), "{good}");
        }
        for bad in ["", "A", "1a", "a_b", "a b", "-a", &"a".repeat(64)] {
            assert!(!is_secret_id(bad), "{bad}");
        }
        assert!(is_secret_id(&"a".repeat(63)));
    }

    #[test]
    fn wipe_zeroes_every_byte() {
        let mut bytes = vec![0xAB; 64];
        wipe(&mut bytes);
        assert!(bytes.iter().all(|b| *b == 0));
    }

    fn wiped() -> usize {
        WIPED.with(std::cell::Cell::get)
    }

    #[test]
    fn dropping_a_secret_or_a_bundle_wipes_its_bytes() {
        let before = wiped();
        drop(Secret::new(vec![7; 32]));
        assert_eq!(
            wiped() - before,
            32,
            "Secret::drop must call wipe over the whole value"
        );
        let before = wiped();
        drop(SecretBundle::from_entries(vec![entry("a", b"12345"), entry("b", b"678")]).unwrap());
        assert_eq!(
            wiped() - before,
            8,
            "every entry of a dropped bundle is wiped"
        );
    }

    #[test]
    fn the_wipe_reaches_the_spare_capacity_of_the_buffer() {
        let mut bytes = Vec::with_capacity(64);
        bytes.extend([0xAB_u8; 40]);
        bytes.truncate(8);
        let before = wiped();
        wipe_buffer(&mut bytes);
        assert_eq!(wiped() - before, 8, "the used bytes go through wipe");
        assert!(bytes.is_empty());
        let capacity = bytes.capacity();
        assert!(capacity >= 40);
        // SAFETY: `zeroize` wrote every byte of the allocation, so all `capacity` bytes are initialised.
        unsafe { bytes.set_len(capacity) };
        assert!(
            bytes.iter().all(|b| *b == 0),
            "no byte of the allocation survives, including those past the length"
        );
    }

    #[test]
    fn debug_prints_no_bytes() {
        let secret = Secret::new(b"canary-value".to_vec());
        let printed = format!("{secret:?} {secret:#?}");
        assert!(!printed.contains("canary"));
        assert!(printed.contains("12 bytes"));
        let bundle = SecretBundle::from_entries(vec![entry("a", b"canary-value")]).unwrap();
        let printed = format!("{bundle:?} {:?}", bundle.get("a").unwrap());
        assert!(!printed.contains("canary"));
        assert!(!printed.contains("99, 97, 110"));
    }

    #[test]
    fn a_bundle_is_sorted_and_refuses_a_repeated_id() {
        let bundle = SecretBundle::from_entries(vec![entry("b", b"22"), entry("a", b"1")]).unwrap();
        let ids: Vec<&str> = bundle.iter().map(|e| e.id.as_str()).collect();
        assert_eq!(ids, ["a", "b"]);
        assert_eq!((bundle.len(), bundle.total_bytes()), (2, 3));
        assert_eq!(
            SecretBundle::from_entries(vec![entry("a", b"1"), entry("a", b"2")]).unwrap_err(),
            DuplicateSecret("a".into())
        );
        assert!(SecretBundle::empty().is_empty());
    }

    #[test]
    fn the_codes_are_spelled_once() {
        assert_eq!(
            [SECRET_MISSING, SECRET_UNREFERENCED, SECRET_REUSED],
            ["SECRET_MISSING", "SECRET_UNREFERENCED", "SECRET_REUSED"]
        );
    }
}
