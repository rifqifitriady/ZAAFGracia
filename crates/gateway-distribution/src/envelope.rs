//! Envelope checks (spec §5.1, §5.4): run first on every snapshot, before
//! fencing. The payload is not parsed here; only its size and digest are.

use crate::proto;

pub const PAYLOAD_FORMAT: &str = "gateway.example.org/v1alpha1+json";
pub const MAX_PAYLOAD_BYTES: usize = 4_194_304;

pub const ENVELOPE_INVALID: &str = "ENVELOPE_INVALID";
pub const PAYLOAD_FORMAT_UNSUPPORTED: &str = "PAYLOAD_FORMAT_UNSUPPORTED";
pub const PAYLOAD_TOO_LARGE: &str = "PAYLOAD_TOO_LARGE";
pub const PAYLOAD_DIGEST_MISMATCH: &str = "PAYLOAD_DIGEST_MISMATCH";
pub const SECRETS_UNSUPPORTED: &str = "SECRETS_UNSUPPORTED";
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

fn fail(code: &str, pointer: &str, message: &str) -> Vec<ApplyFailure> {
    vec![ApplyFailure::new(code, pointer, message)]
}

/// Checks the envelope of `snapshot` for a node running `runtime_version`.
/// The first failing check decides the NACK. `secrets` is checked first and
/// nothing in it is read, stored or logged.
pub fn verify(
    snapshot: proto::Snapshot,
    runtime_version: &str,
) -> Result<VerifiedSnapshot, Vec<ApplyFailure>> {
    if !snapshot.secrets.is_empty() {
        return Err(fail(
            SECRETS_UNSUPPORTED,
            "/secrets",
            "secret bundles are not supported by this node",
        ));
    }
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
    if revision.source_id != format!("control-plane:{set_id}") {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision/source_id",
            "source_id must be control-plane:<deployment_set_id>",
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
        },
        required_capabilities: snapshot.required_capabilities,
        payload: snapshot.runtime_config_json,
        max_stale_seconds: snapshot.max_stale_seconds,
        minimum_runtime_version: snapshot.minimum_runtime_version,
    })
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
        s.secrets.push(proto::SecretMaterial {
            value: b"canary".to_vec(),
            ..Default::default()
        });
        assert_eq!(code(s), SECRETS_UNSUPPORTED);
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
