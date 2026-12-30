//! Envelope checks (spec §5.1, §5.4): run first on every snapshot, before
//! fencing. The payload is not parsed here; only its size and digest are.

use std::sync::Arc;

use gateway_config::{
    MAX_SECRET_BYTES, MAX_SECRET_TOTAL_BYTES, MAX_SECRETS, Secret, SecretBundle, SecretEntry,
    is_secret_id, wipe,
};

use crate::proto;
use crate::source::SourceKind;

pub const PAYLOAD_FORMAT: &str = "gateway.example.org/v1alpha1+json";
pub const MAX_PAYLOAD_BYTES: usize = 4_194_304;

pub const ENVELOPE_INVALID: &str = "ENVELOPE_INVALID";
/// The snapshot comes from another kind of source than the node is
/// configured for (`source` in the bootstrap).
pub const SOURCE_KIND_MISMATCH: &str = "SOURCE_KIND_MISMATCH";
pub const PAYLOAD_FORMAT_UNSUPPORTED: &str = "PAYLOAD_FORMAT_UNSUPPORTED";
pub const PAYLOAD_TOO_LARGE: &str = "PAYLOAD_TOO_LARGE";
pub const PAYLOAD_DIGEST_MISMATCH: &str = "PAYLOAD_DIGEST_MISMATCH";
pub const SECRETS_UNSUPPORTED: &str = "SECRETS_UNSUPPORTED";
pub const SECRET_INVALID: &str = "SECRET_INVALID";
pub const SECRET_TOO_LARGE: &str = "SECRET_TOO_LARGE";
pub const SECRET_DIGEST_MISMATCH: &str = "SECRET_DIGEST_MISMATCH";
pub const SECRETS_DIGEST_MISMATCH: &str = "SECRETS_DIGEST_MISMATCH";
/// Produced at apply time, spelled once in `gateway-config`.
pub use gateway_config::{SECRET_MISSING, SECRET_REUSED, SECRET_UNREFERENCED};

const MAX_VERSION_CHARS: usize = 64;
pub const RUNTIME_TOO_OLD: &str = "RUNTIME_TOO_OLD";
pub const CAPABILITY_MISSING: &str = "CAPABILITY_MISSING";

/// At most this many errors go into one `ApplyResult`.
pub const MAX_ERRORS: usize = 200;
const MAX_CODE_CHARS: usize = 64;
const MAX_POINTER_CHARS: usize = 512;
const MAX_MESSAGE_CHARS: usize = 512;

/// One NACK reason. Messages never carry values, keys or payload bytes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ApplyFailure {
    pub code: String,
    pub pointer: String,
    pub message: String,
}

impl ApplyFailure {
    pub fn new(code: &str, pointer: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            code: code.to_string(),
            pointer: pointer.into(),
            message: message.into(),
        }
    }

    fn to_proto(&self) -> proto::ApplyError {
        let cut = |s: &str, n: usize| s.chars().take(n).collect::<String>();
        proto::ApplyError {
            code: cut(&self.code, MAX_CODE_CHARS),
            pointer: cut(&self.pointer, MAX_POINTER_CHARS),
            message: cut(&self.message, MAX_MESSAGE_CHARS),
        }
    }
}

/// At most `MAX_ERRORS` errors, each field cut to its cap.
pub fn errors_to_proto(failures: &[ApplyFailure]) -> Vec<proto::ApplyError> {
    failures
        .iter()
        .take(MAX_ERRORS)
        .map(ApplyFailure::to_proto)
        .collect()
}

/// A checked revision: the fencing key.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RevisionKey {
    pub source_id: String,
    pub epoch: u64,
    pub generation: u64,
    pub snapshot_id: String,
    pub payload_sha256: [u8; 32],
    /// Digest of the secret bundle; `None` when the bundle is empty.
    pub secrets_sha256: Option<[u8; 32]>,
}

impl RevisionKey {
    pub fn to_proto(&self) -> proto::Revision {
        proto::Revision {
            source_id: self.source_id.clone(),
            epoch: self.epoch.to_string(),
            generation: self.generation,
            snapshot_id: self.snapshot_id.clone(),
            payload_sha256: self.payload_sha256.to_vec(),
        }
    }

    pub fn sha_hex(&self) -> String {
        hex(&self.payload_sha256)
    }
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// SHA-256 over `"<id> <version> <sha256 hex>\n"` for each line, which the
/// caller has sorted by id.
pub fn secrets_digest_of(lines: &[(&str, &str, [u8; 32])]) -> [u8; 32] {
    let mut text = String::new();
    for (id, version, sha) in lines {
        text.push_str(id);
        text.push(' ');
        text.push_str(version);
        text.push(' ');
        text.push_str(&hex(sha));
        text.push('\n');
    }
    openssl::sha::sha256(text.as_bytes())
}

/// The digest of a bundle (its entries are sorted by id).
pub fn secrets_digest(bundle: &SecretBundle) -> [u8; 32] {
    let lines: Vec<(&str, &str, [u8; 32])> = bundle
        .iter()
        .map(|e| (e.id.as_str(), e.version.as_str(), e.sha256))
        .collect();
    secrets_digest_of(&lines)
}

/// A snapshot whose envelope passed every check.
#[derive(Debug, Clone)]
pub struct VerifiedSnapshot {
    pub deployment_set_id: String,
    pub revision: RevisionKey,
    pub required_capabilities: Vec<String>,
    pub payload: Vec<u8>,
    /// The revision's staleness limit in seconds; 0 means none (C3 §10.6).
    pub max_stale_seconds: u64,
    /// Kept for the disk cache, which rebuilds and re-verifies the envelope.
    pub minimum_runtime_version: String,
    /// The verified secrets of the snapshot. Its `Debug` prints ids and
    /// versions only.
    pub secrets: Arc<SecretBundle>,
}

/// Decimal `1 ≤ epoch ≤ 2^63−1` with no leading zeros.
pub fn parse_epoch(text: &str) -> Option<u64> {
    if text.is_empty() || text.starts_with('0') || !text.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    text.parse::<u64>()
        .ok()
        .filter(|e| *e >= 1 && *e <= i64::MAX as u64)
}

/// A lower-case or upper-case 8-4-4-4-12 UUID.
fn is_uuid(text: &str) -> bool {
    let bytes = text.as_bytes();
    bytes.len() == 36
        && bytes.iter().enumerate().all(|(i, b)| match i {
            8 | 13 | 18 | 23 => *b == b'-',
            _ => b.is_ascii_hexdigit(),
        })
}

/// Numeric `MAJOR.MINOR.PATCH`.
fn semver(text: &str) -> Option<(u64, u64, u64)> {
    let mut parts = text.split('.');
    let (a, b, c) = (parts.next()?, parts.next()?, parts.next()?);
    if parts.next().is_some() {
        return None;
    }
    let num = |s: &str| {
        (!s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
            .then(|| s.parse().ok())
            .flatten()
    };
    Some((num(a)?, num(b)?, num(c)?))
}

fn fail(code: &str, pointer: &str, message: impl Into<String>) -> Vec<ApplyFailure> {
    vec![ApplyFailure::new(code, pointer, message)]
}

/// `verify_for` a node whose source is the control plane.
pub fn verify(
    snapshot: proto::Snapshot,
    runtime_version: &str,
) -> Result<VerifiedSnapshot, Vec<ApplyFailure>> {
    verify_for(snapshot, runtime_version, SourceKind::ControlPlane)
}

/// Checks the envelope of `snapshot` for a node running `runtime_version`
/// that takes its configuration from `source`. The first failing check
/// decides the NACK. `secrets` is checked first; the values are moved into
/// wiped-on-drop `Secret`s and never logged.
pub fn verify_for(
    snapshot: proto::Snapshot,
    runtime_version: &str,
    source: SourceKind,
) -> Result<VerifiedSnapshot, Vec<ApplyFailure>> {
    let mut secrets = snapshot.secrets;
    let bundle = match check_secrets(&mut secrets, &snapshot.secrets_sha256) {
        Ok(bundle) => bundle,
        Err(failure) => {
            for message in &mut secrets {
                wipe(&mut message.value);
            }
            return Err(vec![failure]);
        }
    };
    if snapshot.payload_format != PAYLOAD_FORMAT {
        return Err(fail(
            PAYLOAD_FORMAT_UNSUPPORTED,
            "/payload_format",
            "this node accepts only gateway.example.org/v1alpha1+json",
        ));
    }
    if snapshot.runtime_config_json.len() > MAX_PAYLOAD_BYTES {
        return Err(fail(
            PAYLOAD_TOO_LARGE,
            "/runtime_config_json",
            "the payload is larger than 4194304 bytes",
        ));
    }
    let set_id = snapshot.deployment_set_id;
    if !is_uuid(&set_id) {
        return Err(fail(
            ENVELOPE_INVALID,
            "/deployment_set_id",
            "deployment_set_id must be a UUID",
        ));
    }
    let Some(revision) = snapshot.revision else {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision",
            "the revision is missing",
        ));
    };
    if !source.owns(&revision.source_id) {
        return Err(fail(
            SOURCE_KIND_MISMATCH,
            "/revision/source_id",
            format!(
                "this node takes its configuration from the {} source only",
                source.as_str()
            ),
        ));
    }
    if revision.source_id != source.source_id(&set_id) {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision/source_id",
            format!("source_id must be {}:<deployment_set_id>", source.as_str()),
        ));
    }
    let Some(epoch) = parse_epoch(&revision.epoch) else {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision/epoch",
            "epoch must be a decimal from 1 to 2^63-1",
        ));
    };
    if revision.generation == 0 || revision.generation > i64::MAX as u64 {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision/generation",
            "generation must be from 1 to 2^63-1",
        ));
    }
    if revision.snapshot_id != format!("{set_id}/{epoch}/{}", revision.generation) {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision/snapshot_id",
            "snapshot_id must be <set_id>/<epoch>/<generation>",
        ));
    }
    let Ok(payload_sha256) = <[u8; 32]>::try_from(revision.payload_sha256.as_slice()) else {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision/payload_sha256",
            "payload_sha256 must be 32 bytes",
        ));
    };
    if !snapshot.minimum_runtime_version.is_empty() {
        let (Some(minimum), Some(running)) = (
            semver(&snapshot.minimum_runtime_version),
            semver(runtime_version),
        ) else {
            return Err(fail(
                ENVELOPE_INVALID,
                "/minimum_runtime_version",
                "minimum_runtime_version must be MAJOR.MINOR.PATCH",
            ));
        };
        if running < minimum {
            return Err(fail(
                RUNTIME_TOO_OLD,
                "/minimum_runtime_version",
                "this gatewayd is older than the snapshot requires",
            ));
        }
    }
    if openssl::sha::sha256(&snapshot.runtime_config_json) != payload_sha256 {
        return Err(fail(
            PAYLOAD_DIGEST_MISMATCH,
            "/revision/payload_sha256",
            "the payload does not match payload_sha256",
        ));
    }
    Ok(VerifiedSnapshot {
        deployment_set_id: set_id,
        revision: RevisionKey {
            source_id: revision.source_id,
            epoch,
            generation: revision.generation,
            snapshot_id: revision.snapshot_id,
            payload_sha256,
            secrets_sha256: (!bundle.is_empty()).then(|| secrets_digest(&bundle)),
        },
        required_capabilities: snapshot.required_capabilities,
        payload: snapshot.runtime_config_json,
        max_stale_seconds: snapshot.max_stale_seconds,
        minimum_runtime_version: snapshot.minimum_runtime_version,
        secrets: Arc::new(bundle),
    })
}

/// 1 to `MAX_VERSION_CHARS` characters of ASCII letters, digits, `.`, `_` and
/// `-`. Nothing else, so a version can never contain the space or the newline
/// that separate the fields of the bundle digest.
fn is_secret_version(text: &str) -> bool {
    (1..=MAX_VERSION_CHARS).contains(&text.len())
        && text
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

/// The secret checks of spec 9.3, in table order. On success the values are
/// moved out of the messages into `Secret`s and the messages hold empty
/// vectors.
fn check_secrets(
    secrets: &mut [proto::SecretMaterial],
    claimed_digest: &[u8],
) -> Result<SecretBundle, ApplyFailure> {
    let failure =
        |code: &str, pointer: String, message: &str| ApplyFailure::new(code, pointer, message);
    let mut seen = std::collections::BTreeSet::new();
    for (i, m) in secrets.iter().enumerate() {
        let pointer = || format!("/secrets/{i}");
        let well_formed = is_secret_id(&m.secret_id)
            && is_secret_version(&m.version)
            && matches!(
                m.media_type.as_str(),
                "application/x-pem-file" | "application/octet-stream"
            )
            && !m.value.is_empty()
            && m.sha256.len() == 32;
        if !well_formed {
            return Err(failure(
                SECRET_INVALID,
                pointer(),
                "the secret is malformed",
            ));
        }
        if !seen.insert(m.secret_id.clone()) {
            return Err(failure(
                SECRET_INVALID,
                pointer(),
                "the secret id is repeated",
            ));
        }
    }
    let mut total = 0usize;
    if secrets.len() > MAX_SECRETS {
        return Err(failure(
            SECRET_TOO_LARGE,
            "/secrets".into(),
            "there are more than 64 secrets",
        ));
    }
    for (i, m) in secrets.iter().enumerate() {
        if m.value.len() > MAX_SECRET_BYTES {
            return Err(failure(
                SECRET_TOO_LARGE,
                format!("/secrets/{i}"),
                "a secret is larger than 1048576 bytes",
            ));
        }
        total += m.value.len();
    }
    if total > MAX_SECRET_TOTAL_BYTES {
        return Err(failure(
            SECRET_TOO_LARGE,
            "/secrets".into(),
            "the secrets are larger than 3145728 bytes in total",
        ));
    }
    for (i, m) in secrets.iter().enumerate() {
        if openssl::sha::sha256(&m.value)[..] != m.sha256[..] {
            return Err(failure(
                SECRET_DIGEST_MISMATCH,
                format!("/secrets/{i}/sha256"),
                "a secret does not match its sha256",
            ));
        }
    }
    let entries: Vec<SecretEntry> = secrets
        .iter_mut()
        .map(|m| SecretEntry {
            id: std::mem::take(&mut m.secret_id),
            version: std::mem::take(&mut m.version),
            media_type: std::mem::take(&mut m.media_type),
            sha256: <[u8; 32]>::try_from(m.sha256.as_slice()).expect("length checked above"),
            value: Secret::new(std::mem::take(&mut m.value)),
        })
        .collect();
    let bundle = SecretBundle::from_entries(entries).expect("ids checked above");
    let expected = if bundle.is_empty() {
        Vec::new()
    } else {
        secrets_digest(&bundle).to_vec()
    };
    if claimed_digest != expected.as_slice() {
        return Err(failure(
            SECRETS_DIGEST_MISMATCH,
            "/secrets_sha256".into(),
            "the bundle does not match secrets_sha256",
        ));
    }
    Ok(bundle)
}

/// `CAPABILITY_MISSING`, one error per required name this node lacks, with
/// pointer `/required_capabilities/<i>`.
pub fn missing_capabilities(required: &[String], supported: &[String]) -> Vec<ApplyFailure> {
    required
        .iter()
        .enumerate()
        .filter(|(_, name)| !supported.contains(name))
        .map(|(i, _)| {
            ApplyFailure::new(
                CAPABILITY_MISSING,
                format!("/required_capabilities/{i}"),
                "this node does not support a required capability",
            )
        })
        .collect()
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    pub const SET: &str = "6f1c1b7e-2f0a-4c55-9d43-0d1f5a3b9e21";

    /// A valid snapshot of `payload` at `epoch`/`generation`.
    pub fn snapshot(epoch: u64, generation: u64, payload: &[u8]) -> proto::Snapshot {
        proto::Snapshot {
            deployment_set_id: SET.into(),
            revision: Some(proto::Revision {
                source_id: format!("control-plane:{SET}"),
                epoch: epoch.to_string(),
                generation,
                snapshot_id: format!("{SET}/{epoch}/{generation}"),
                payload_sha256: openssl::sha::sha256(payload).to_vec(),
            }),
            payload_format: PAYLOAD_FORMAT.into(),
            runtime_config_json: payload.to_vec(),
            required_capabilities: vec!["routing".into(), "managed".into()],
            secrets: vec![],
            secrets_sha256: Vec::new(),
            max_stale_seconds: 0,
            minimum_runtime_version: String::new(),
        }
    }

    fn code(snapshot: proto::Snapshot) -> String {
        verify(snapshot, "0.2.0").unwrap_err()[0].code.clone()
    }

    pub fn material(id: &str, version: &str, value: &[u8]) -> proto::SecretMaterial {
        proto::SecretMaterial {
            secret_id: id.into(),
            version: version.into(),
            media_type: "application/x-pem-file".into(),
            value: value.to_vec(),
            sha256: openssl::sha::sha256(value).to_vec(),
        }
    }

    /// `snapshot(..)` with `secrets` and the digest a control plane would send.
    pub fn with_secrets(
        mut snapshot: proto::Snapshot,
        secrets: Vec<proto::SecretMaterial>,
    ) -> proto::Snapshot {
        let mut lines: Vec<(&str, &str, [u8; 32])> = secrets
            .iter()
            .map(|m| {
                (
                    m.secret_id.as_str(),
                    m.version.as_str(),
                    openssl::sha::sha256(&m.value),
                )
            })
            .collect();
        lines.sort_by(|a, b| a.0.cmp(b.0));
        snapshot.secrets_sha256 = if lines.is_empty() {
            Vec::new()
        } else {
            secrets_digest_of(&lines).to_vec()
        };
        snapshot.secrets = secrets;
        snapshot
    }

    #[test]
    fn the_shared_vector_gives_the_same_digest() {
        let text = include_str!("../../../contracts/config/test-vectors/secrets-sha256-v1.json");
        let vector: serde_json::Value = serde_json::from_str(text).unwrap();
        for case in vector["cases"].as_array().unwrap() {
            let mut lines: Vec<(String, String, [u8; 32])> = case["secrets"]
                .as_array()
                .unwrap()
                .iter()
                .map(|s| {
                    let value = s["value"].as_str().unwrap().as_bytes();
                    (
                        s["id"].as_str().unwrap().to_string(),
                        s["version"].as_str().unwrap().to_string(),
                        openssl::sha::sha256(value),
                    )
                })
                .collect();
            lines.sort_by(|a, b| a.0.cmp(&b.0));
            let refs: Vec<(&str, &str, [u8; 32])> = lines
                .iter()
                .map(|(a, b, c)| (a.as_str(), b.as_str(), *c))
                .collect();
            assert_eq!(
                hex(&secrets_digest_of(&refs)),
                case["secrets_sha256"].as_str().unwrap(),
                "{}",
                case["name"]
            );
            for (id, _, sha) in &lines {
                assert_eq!(hex(sha), case["value_sha256"][id].as_str().unwrap());
            }
        }
    }

    #[test]
    fn a_bundle_is_verified_and_its_values_leave_the_message() {
        let secrets = vec![
            material("beta", "2", b"fake-b"),
            material("alpha", "1", b"fake-a"),
        ];
        let verified = verify(with_secrets(snapshot(1, 1, b"{}"), secrets), "0.2.0").unwrap();
        assert_eq!(verified.secrets.len(), 2);
        assert_eq!(
            verified.secrets.get("alpha").unwrap().value.expose(),
            b"fake-a"
        );
        assert_eq!(
            verified.revision.secrets_sha256,
            Some(secrets_digest(&verified.secrets))
        );
        let empty = verify(snapshot(1, 1, b"{}"), "0.2.0").unwrap();
        assert!(empty.secrets.is_empty() && empty.revision.secrets_sha256.is_none());
    }

    /// A verified snapshot holds values; neither `{:?}` nor `{:#?}` may print them.
    #[test]
    fn a_verified_snapshot_never_prints_a_value() {
        let secrets = vec![material("alpha", "1", b"canary-fake-pattern-7f3a")];
        let verified = verify(with_secrets(snapshot(1, 1, b"{}"), secrets), "0.2.0").unwrap();
        let printed = format!("{verified:?} {verified:#?}");
        assert!(!printed.contains("canary"));
        assert!(!printed.contains("99, 97, 110"));
        assert!(printed.contains("alpha"));
    }

    #[test]
    fn each_secret_rule_has_its_code_and_pointer() {
        let bad = |edit: &dyn Fn(&mut Vec<proto::SecretMaterial>)| {
            let mut secrets = vec![
                material("alpha", "1", b"fake-a"),
                material("beta", "1", b"fake-b"),
            ];
            edit(&mut secrets);
            let snapshot = with_secrets(snapshot(1, 1, b"{}"), secrets);
            let failure = verify(snapshot, "0.2.0").unwrap_err().remove(0);
            (failure.code, failure.pointer)
        };
        let invalid = |pointer: &str| (SECRET_INVALID.to_string(), pointer.to_string());
        assert_eq!(
            bad(&|s| s[1].secret_id = "Beta".into()),
            invalid("/secrets/1")
        );
        assert_eq!(
            bad(&|s| s[1].secret_id = "alpha".into()),
            invalid("/secrets/1")
        );
        assert_eq!(
            bad(&|s| s[0].version = String::new()),
            invalid("/secrets/0")
        );
        assert_eq!(
            bad(&|s| s[0].version = "v".repeat(65)),
            invalid("/secrets/0")
        );
        assert_eq!(
            bad(&|s| s[0].media_type = "text/plain".into()),
            invalid("/secrets/0")
        );
        assert_eq!(bad(&|s| s[0].value.clear()), invalid("/secrets/0"));
        assert_eq!(
            bad(&|s| s[0].value = vec![1; MAX_SECRET_BYTES + 1]),
            (SECRET_TOO_LARGE.into(), "/secrets/0".into())
        );
        assert_eq!(
            bad(&|s| s[0].sha256 = vec![0; 32]),
            (SECRET_DIGEST_MISMATCH.into(), "/secrets/0/sha256".into())
        );
        assert_eq!(bad(&|s| s[0].sha256 = vec![0; 5]), invalid("/secrets/0"));
    }

    #[test]
    fn a_version_is_a_short_word_without_separators() {
        let version_of = |version: &str| {
            let secrets = vec![material("alpha", version, b"fake-a")];
            verify(with_secrets(snapshot(1, 1, b"{}"), secrets), "0.2.0")
                .map(|_| ())
                .map_err(|f| (f[0].code.clone(), f[0].pointer.clone()))
        };
        for good in ["1", "v2", "2026-12-26.rev_3", "A", &"v".repeat(64)] {
            assert!(version_of(good).is_ok(), "{good}");
        }
        for bad in [
            "",
            "a b",
            "a\nb",
            "1 deadbeef\nzeta 2",
            "a:b",
            "tab\t",
            "caf\u{e9}",
            &"v".repeat(65),
        ] {
            assert_eq!(
                version_of(bad),
                Err((SECRET_INVALID.to_string(), "/secrets/0".to_string())),
                "{bad:?}"
            );
        }
    }

    #[test]
    fn the_octet_stream_media_type_is_accepted() {
        let mut m = material("alpha", "1", b"fake-a");
        m.media_type = "application/octet-stream".into();
        assert!(verify(with_secrets(snapshot(1, 1, b"{}"), vec![m]), "0.2.0").is_ok());
    }

    #[test]
    fn the_limits_accept_exactly_their_value() {
        // 64 secrets are accepted, 65 are not.
        let secrets = |n: usize| -> Vec<_> {
            (0..n)
                .map(|i| material(&format!("s{i}"), "1", b"x"))
                .collect()
        };
        let ok = verify(
            with_secrets(snapshot(1, 1, b"{}"), secrets(MAX_SECRETS)),
            "0.2.0",
        );
        assert_eq!(ok.unwrap().secrets.len(), MAX_SECRETS);
        let refused = verify(
            with_secrets(snapshot(1, 1, b"{}"), secrets(MAX_SECRETS + 1)),
            "0.2.0",
        );
        assert_eq!(refused.unwrap_err()[0].code, SECRET_TOO_LARGE);
        // One value of exactly 1 MiB is accepted, one byte more is not.
        let one = |n: usize| vec![material("alpha", "1", &vec![1; n])];
        assert!(
            verify(
                with_secrets(snapshot(1, 1, b"{}"), one(MAX_SECRET_BYTES)),
                "0.2.0"
            )
            .is_ok()
        );
        let refused = verify(
            with_secrets(snapshot(1, 1, b"{}"), one(MAX_SECRET_BYTES + 1)),
            "0.2.0",
        );
        assert_eq!(refused.unwrap_err()[0].code, SECRET_TOO_LARGE);
        // A total of exactly 3 MiB is accepted, one byte more is not.
        let total = |extra: usize| -> Vec<_> {
            let mut list: Vec<_> = (0..2)
                .map(|i| material(&format!("s{i}"), "1", &vec![1; MAX_SECRET_BYTES]))
                .collect();
            list.push(material("s2", "1", &vec![2; MAX_SECRET_BYTES - 1 + extra]));
            list
        };
        let ok = verify(with_secrets(snapshot(1, 1, b"{}"), total(1)), "0.2.0").unwrap();
        assert_eq!(ok.secrets.total_bytes(), MAX_SECRET_TOTAL_BYTES);
        // Four values of 1 MiB would be over the total; the single-value cap
        // is met, so only the total rule can refuse this one.
        let mut over = total(1);
        over.push(material("s3", "1", b"x"));
        let failure = verify(with_secrets(snapshot(1, 1, b"{}"), over), "0.2.0").unwrap_err();
        assert_eq!(
            (failure[0].code.as_str(), failure[0].pointer.as_str()),
            (SECRET_TOO_LARGE, "/secrets")
        );
    }

    #[test]
    fn counts_and_totals_are_capped() {
        let many: Vec<_> = (0..65)
            .map(|i| material(&format!("s{i}"), "1", b"x"))
            .collect();
        let failure = verify(with_secrets(snapshot(1, 1, b"{}"), many), "0.2.0").unwrap_err();
        assert_eq!(failure[0].code, SECRET_TOO_LARGE);
        let big: Vec<_> = (0..4)
            .map(|i| material(&format!("s{i}"), "1", &vec![1; 900_000]))
            .collect();
        let failure = verify(with_secrets(snapshot(1, 1, b"{}"), big), "0.2.0").unwrap_err();
        assert_eq!(
            (failure[0].code.as_str(), failure[0].pointer.as_str()),
            (SECRET_TOO_LARGE, "/secrets")
        );
    }

    #[test]
    fn a_swapped_bundle_does_not_match_the_snapshot_digest() {
        let mut s = with_secrets(
            snapshot(1, 1, b"{}"),
            vec![material("alpha", "1", b"fake-a")],
        );
        s.secrets = vec![material("alpha", "1", b"fake-other")];
        let failure = verify(s, "0.2.0").unwrap_err();
        assert_eq!(failure[0].code, SECRETS_DIGEST_MISMATCH);
        let mut s = snapshot(1, 1, b"{}");
        s.secrets_sha256 = vec![9; 32];
        assert_eq!(
            verify(s, "0.2.0").unwrap_err()[0].code,
            SECRETS_DIGEST_MISMATCH
        );
        let mut s = with_secrets(
            snapshot(1, 1, b"{}"),
            vec![material("alpha", "1", b"fake-a")],
        );
        s.secrets_sha256.clear();
        assert_eq!(
            verify(s, "0.2.0").unwrap_err()[0].code,
            SECRETS_DIGEST_MISMATCH
        );
    }

    #[test]
    fn no_failure_message_carries_a_value() {
        let mut secrets = vec![material("alpha", "1", b"canary-value")];
        secrets[0].sha256 = vec![0; 32];
        let failures = verify(with_secrets(snapshot(1, 1, b"{}"), secrets), "0.2.0").unwrap_err();
        for f in failures {
            assert!(!format!("{f:?}").contains("canary"));
        }
    }

    #[test]
    fn a_valid_envelope_is_verified() {
        let verified = verify(snapshot(3, 7, b"{}"), "0.2.0").unwrap();
        assert_eq!(
            (verified.revision.epoch, verified.revision.generation),
            (3, 7)
        );
        assert_eq!(verified.revision.snapshot_id, format!("{SET}/3/7"));
        assert_eq!(verified.revision.to_proto().epoch, "3");
        assert_eq!(verified.payload, b"{}");
    }

    #[test]
    fn each_envelope_rule_has_its_code() {
        let mut s = snapshot(1, 1, b"{}");
        s.payload_format = "gateway.runtime/v1alpha1+json".into();
        assert_eq!(code(s), PAYLOAD_FORMAT_UNSUPPORTED);
        let big = vec![b' '; MAX_PAYLOAD_BYTES + 1];
        assert_eq!(code(snapshot(1, 1, &big)), PAYLOAD_TOO_LARGE);
        assert!(verify(snapshot(1, 1, &big[1..]), "0.2.0").is_ok());
        let mut s = snapshot(1, 1, b"{}");
        s.revision.as_mut().unwrap().payload_sha256 = vec![0; 32];
        assert_eq!(code(s), PAYLOAD_DIGEST_MISMATCH);
    }

    #[test]
    fn malformed_revisions_are_envelope_invalid() {
        let edits: Vec<fn(&mut proto::Snapshot)> = vec![
            |s| s.revision = None,
            |s| s.deployment_set_id = "not-a-uuid".into(),
            |s| s.revision.as_mut().unwrap().source_id = "control-plane:other".into(),
            |s| s.revision.as_mut().unwrap().epoch = "0".into(),
            |s| s.revision.as_mut().unwrap().epoch = "01".into(),
            |s| s.revision.as_mut().unwrap().epoch = "9223372036854775808".into(),
            |s| s.revision.as_mut().unwrap().epoch = "-1".into(),
            |s| s.revision.as_mut().unwrap().generation = 0,
            |s| s.revision.as_mut().unwrap().snapshot_id = "x/1/1".into(),
            |s| s.revision.as_mut().unwrap().payload_sha256 = vec![1; 31],
            |s| s.minimum_runtime_version = "1.2".into(),
        ];
        for (i, edit) in edits.into_iter().enumerate() {
            let mut s = snapshot(1, 1, b"{}");
            edit(&mut s);
            assert_eq!(code(s), ENVELOPE_INVALID, "edit {i}");
        }
        assert_eq!(parse_epoch("9223372036854775807"), Some(i64::MAX as u64));
    }

    /// The generation has the same range as the epoch: 1 to 2^63-1, and the message says so.
    #[test]
    fn the_generation_ranges_from_1_to_2_pow_63_minus_1() {
        let max = i64::MAX as u64;
        assert!(verify(snapshot(1, max, b"{}"), "0.2.0").is_ok());
        for generation in [0, max + 1, u64::MAX] {
            let errors = verify(snapshot(1, generation, b"{}"), "0.2.0").unwrap_err();
            assert_eq!(
                (
                    errors[0].code.as_str(),
                    errors[0].pointer.as_str(),
                    errors[0].message.as_str()
                ),
                (
                    ENVELOPE_INVALID,
                    "/revision/generation",
                    "generation must be from 1 to 2^63-1"
                ),
                "generation {generation}"
            );
        }
    }

    fn kubernetes_snapshot(epoch: u64, generation: u64) -> proto::Snapshot {
        let mut s = snapshot(epoch, generation, b"{}");
        s.revision.as_mut().unwrap().source_id = format!("kubernetes:{SET}");
        s
    }

    #[test]
    fn a_node_accepts_only_snapshots_of_its_own_source_kind() {
        let own = verify_for(kubernetes_snapshot(1, 1), "0.2.0", SourceKind::Kubernetes).unwrap();
        assert_eq!(own.revision.source_id, format!("kubernetes:{SET}"));
        assert!(verify_for(snapshot(1, 1, b"{}"), "0.2.0", SourceKind::ControlPlane).is_ok());
        // `verify` is the control-plane form.
        assert_eq!(code(kubernetes_snapshot(1, 1)), SOURCE_KIND_MISMATCH);
        let errors =
            verify_for(snapshot(1, 1, b"{}"), "0.2.0", SourceKind::Kubernetes).unwrap_err();
        assert_eq!(errors.len(), 1);
        assert_eq!(
            (errors[0].code.as_str(), errors[0].pointer.as_str()),
            (SOURCE_KIND_MISMATCH, "/revision/source_id")
        );
        assert!(!errors[0].message.contains(SET), "no id in the message");
    }

    #[test]
    fn a_source_id_that_names_no_known_prefix_is_a_mismatch_and_a_wrong_set_is_invalid() {
        for text in ["standalone:x", "x", ""] {
            let mut s = kubernetes_snapshot(1, 1);
            s.revision.as_mut().unwrap().source_id = text.into();
            let errors = verify_for(s, "0.2.0", SourceKind::Kubernetes).unwrap_err();
            assert_eq!(errors[0].code, SOURCE_KIND_MISMATCH, "{text:?}");
        }
        let mut s = kubernetes_snapshot(1, 1);
        s.revision.as_mut().unwrap().source_id = "kubernetes:other".into();
        let errors = verify_for(s, "0.2.0", SourceKind::Kubernetes).unwrap_err();
        assert_eq!(errors[0].code, ENVELOPE_INVALID);
        assert_eq!(
            errors[0].message,
            "source_id must be kubernetes:<deployment_set_id>"
        );
    }

    /// The Kubernetes controller sends 30 to 3600 seconds; only the control
    /// plane keeps a floor of 1800, and that floor is its own, not the node's.
    #[test]
    fn a_short_staleness_limit_is_accepted_by_the_node() {
        for seconds in [1, 30, 3600] {
            let mut s = kubernetes_snapshot(1, 1);
            s.max_stale_seconds = seconds;
            let verified = verify_for(s, "0.2.0", SourceKind::Kubernetes).unwrap();
            assert_eq!(verified.max_stale_seconds, seconds);
        }
    }

    #[test]
    fn minimum_runtime_version_compares_numerically() {
        let mut s = snapshot(1, 1, b"{}");
        s.minimum_runtime_version = "0.10.0".into();
        assert_eq!(code(s.clone()), RUNTIME_TOO_OLD);
        assert!(verify(s, "0.10.0").is_ok());
    }

    #[test]
    fn missing_capabilities_have_one_error_each() {
        let required = vec![
            "routing".to_string(),
            "unknown_cap".into(),
            "lua_plugins".into(),
        ];
        let supported = vec!["routing".to_string(), "managed".into()];
        let missing = missing_capabilities(&required, &supported);
        let pointers: Vec<_> = missing.iter().map(|m| m.pointer.as_str()).collect();
        assert_eq!(
            pointers,
            ["/required_capabilities/1", "/required_capabilities/2"]
        );
        assert!(missing.iter().all(|m| m.code == CAPABILITY_MISSING));
    }

    #[test]
    fn errors_are_capped_in_count_and_length() {
        let failures: Vec<_> = (0..250)
            .map(|_| ApplyFailure::new(&"C".repeat(70), "/p".repeat(300), "m".repeat(600)))
            .collect();
        let errors = errors_to_proto(&failures);
        assert_eq!(errors.len(), MAX_ERRORS);
        assert_eq!(
            (
                errors[0].code.len(),
                errors[0].pointer.len(),
                errors[0].message.len()
            ),
            (64, 512, 512)
        );
    }
}
