//! Downstream client certificates (spec 8): the listener's
//! `client_auth` block and the `client_cert` policy that maps a verified
//! certificate to a consumer. The shapes live here, apart from `model.rs`,
//! with the value checks of `structure.rs` and the cross-reference checks of
//! `compile.rs` that belong to them.

use serde::{Deserialize, Serialize};

use crate::authorization::{is_consumer_id, is_slug};
use crate::error::{Problem, codes};
use crate::model::{Listener, ListenerProtocol};

/// `client_auth.max_chain_depth` when it is absent: at most this many
/// intermediate CA certificates between the client certificate and a trust
/// anchor (OpenSSL's verify depth).
pub const DEFAULT_MAX_CHAIN_DEPTH: u64 = 3;
/// Most mappings, and most revoked fingerprints, one policy holds.
pub const MAX_CERT_ENTRIES: usize = 1000;
/// Most scopes and most roles one mapping row carries.
pub const MAX_MAPPING_VALUES: usize = 8;
/// Longest scope or role of a mapping row, in bytes.
pub const MAX_MAPPING_VALUE_BYTES: usize = 32;

/// `listeners[].client_auth`: which client certificates the TLS handshake
/// accepts. It decides nothing about who the caller is.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ClientAuth {
    /// Absent: `optional`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<ClientAuthMode>,
    /// PEM bundle of trust anchors; exactly one of `ca_file` and `ca_ref`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ca_file: Option<String>,
    /// Id of a secret holding the bundle (managed mode only).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ca_ref: Option<String>,
    /// Absent: [`DEFAULT_MAX_CHAIN_DEPTH`].
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_chain_depth: Option<u64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ClientAuthMode {
    /// A presented certificate must verify; an absent one is allowed, and the
    /// routes decide with a `client_cert` policy.
    Optional,
    /// The handshake fails without a verified certificate.
    Required,
}

/// Where a listener's trust anchors come from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CaSource<'a> {
    File(&'a str),
    Ref(&'a str),
}

impl ClientAuth {
    /// `None` only for a combination the structure check refuses.
    pub fn ca_source(&self) -> Option<CaSource<'_>> {
        match (self.ca_file.as_deref(), self.ca_ref.as_deref()) {
            (Some(file), None) => Some(CaSource::File(file)),
            (None, Some(id)) => Some(CaSource::Ref(id)),
            _ => None,
        }
    }

    pub fn mode(&self) -> ClientAuthMode {
        self.mode.unwrap_or(ClientAuthMode::Optional)
    }

    pub fn max_chain_depth(&self) -> u64 {
        self.max_chain_depth.unwrap_or(DEFAULT_MAX_CHAIN_DEPTH)
    }
}

/// A list field whose presence matters: absent is `None`, and a present
/// value must be a list (`null` is refused, as the schema refuses it).
fn present_list<'de, D, T>(deserializer: D) -> Result<Option<Vec<T>>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    Vec::<T>::deserialize(deserializer).map(Some)
}

/// `kind: client_cert`: maps a certificate the listener verified to a
/// consumer. Reads the connection's certificate only.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ClientCertPolicy {
    pub id: String,
    /// One to 1,000 rows, or absent when `credential_set` names the rows. A
    /// certificate that matches no row is refused. Whether the field is
    /// present matters: with `credential_set` it must be absent, even as `[]`.
    #[serde(
        default,
        deserialize_with = "present_list",
        skip_serializing_if = "Option::is_none"
    )]
    pub mappings: Option<Vec<CertMapping>>,
    /// A key set of kind `client_cert` that holds the rows, the consumers and
    /// the revocations (managed mode only). Exclusive with `mappings`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub credential_set: Option<String>,
    /// Certificates that are refused even though the listener verified them
    /// and a mapping matches. Static form only: the revocations of a key set
    /// live in the set, so with `credential_set` the field must be absent,
    /// even as `[]`.
    #[serde(
        default,
        deserialize_with = "present_list",
        skip_serializing_if = "Option::is_none"
    )]
    pub revoked: Option<Vec<CertRevocation>>,
    /// Says that a route may bind this policy without an `authorization`
    /// policy: any mapped certificate passes.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub allow_any_authenticated: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub identity: Option<ClientCertIdentity>,
}

/// One row of `mappings`: exactly one of `san_uri`, `san_dns` and
/// `spki_sha256`, and the consumer it stands for.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CertMapping {
    /// A URI subject alternative name, compared as a string.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub san_uri: Option<String>,
    /// A DNS subject alternative name: exact, lower case, no wildcard.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub san_dns: Option<String>,
    /// SHA-256 of the certificate's SubjectPublicKeyInfo, 64 lower-case hex
    /// characters.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub spki_sha256: Option<String>,
    pub consumer: String,
    /// Absent: `default`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tenant: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub scopes: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub roles: Vec<String>,
}

/// One revoked certificate: exactly one of `cert_sha256` (the whole
/// certificate) and `spki_sha256` (its key, so a renewed certificate of the
/// same key stays refused).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CertRevocation {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cert_sha256: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub spki_sha256: Option<String>,
}

/// `client_cert.identity`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ClientCertIdentity {
    /// Whether the gateway sets identity headers for the upstream. Absent:
    /// false.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub forward: Option<bool>,
}

fn problem(code: &'static str, pointer: String, message: &str) -> Problem {
    Problem::new(code, pointer, message)
}

fn is_hex64(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// A URI as a certificate carries it: a scheme, a colon, and visible ASCII
/// only, at most 512 bytes. The static form and the entries of a key set use
/// this one grammar.
pub fn is_san_uri(value: &str) -> bool {
    let Some((scheme, rest)) = value.split_once(':') else {
        return false;
    };
    value.len() <= 512
        && !rest.is_empty()
        && scheme
            .bytes()
            .next()
            .is_some_and(|b| b.is_ascii_alphabetic())
        && scheme
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'))
        && value.bytes().all(|b| (0x21..=0x7e).contains(&b))
}

/// A lower-case DNS name without a wildcard, a trailing dot or an empty label.
pub fn is_san_dns_name(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 253
        && value.split('.').all(|label| {
            (1..=63).contains(&label.len())
                && label
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-' || b == b'_')
                && !label.starts_with('-')
                && !label.ends_with('-')
        })
}

fn is_value(value: &str) -> bool {
    (1..=MAX_MAPPING_VALUE_BYTES).contains(&value.len())
        && value.bytes().all(|b| (0x21..=0x7e).contains(&b))
}

/// The value checks of one listener's `client_auth` block (a listener that is
/// not HTTPS is reported by `compile_config`, which sees the protocol).
pub(crate) fn check_listener(index: usize, listener: &Listener) -> Vec<Problem> {
    let Some(auth) = &listener.client_auth else {
        return Vec::new();
    };
    let p = format!("/spec/listeners/{index}/client_auth");
    let mut out = Vec::new();
    if auth.ca_source().is_none() {
        out.push(problem(
            codes::INVALID_VALUE,
            p.clone(),
            "client_auth takes exactly one of ca_file and ca_ref",
        ));
    }
    if let Some(file) = &auth.ca_file
        && !(1..=512).contains(&file.chars().count())
    {
        out.push(problem(
            codes::SCHEMA_VIOLATION,
            format!("{p}/ca_file"),
            "length must be between 1 and 512",
        ));
    }
    if let Some(id) = &auth.ca_ref
        && !is_secret_id_shape(id)
    {
        out.push(problem(
            codes::SCHEMA_VIOLATION,
            format!("{p}/ca_ref"),
            "must match ^[a-z][a-z0-9-]{0,62}$ (lowercase letter, then up to 62 lowercase letters, digits or hyphens)",
        ));
    }
    if let Some(depth) = auth.max_chain_depth
        && !(1..=8).contains(&depth)
    {
        out.push(problem(
            codes::SCHEMA_VIOLATION,
            format!("{p}/max_chain_depth"),
            "must be between 1 and 8",
        ));
    }
    out
}

fn is_secret_id_shape(id: &str) -> bool {
    crate::secret::is_secret_id(id)
}

/// A listener that has `client_auth` and is not HTTPS.
pub(crate) fn check_protocol(index: usize, listener: &Listener) -> Option<Problem> {
    (listener.client_auth.is_some() && listener.protocol != ListenerProtocol::Https).then(|| {
        problem(
            codes::MISSING_DEPENDENCY,
            format!("/spec/listeners/{index}/client_auth"),
            "client_auth needs an HTTPS listener",
        )
    })
}

/// The value checks of one `client_cert` policy.
pub(crate) fn check_policy(index: usize, policy: &ClientCertPolicy) -> Vec<Problem> {
    let p = format!("/spec/policies/{index}");
    let mut out = Vec::new();
    let count = |out: &mut Vec<Problem>, pointer: String, len: usize, min: usize| {
        if len < min {
            out.push(problem(
                codes::SCHEMA_VIOLATION,
                pointer,
                &format!("must contain at least {min} item(s)"),
            ));
        } else if len > MAX_CERT_ENTRIES {
            out.push(problem(
                codes::SCHEMA_VIOLATION,
                pointer,
                &format!("must contain at most {MAX_CERT_ENTRIES} item(s)"),
            ));
        }
    };
    // Exactly one source of rows: the document's own, or a key set. With a
    // key set the revocations are the set's. Presence decides, as in the
    // schema: a `mappings` or `revoked` field is refused beside a key set
    // even when it is `[]`.
    let mappings: &[CertMapping] = policy.mappings.as_deref().unwrap_or_default();
    let revoked: &[CertRevocation] = policy.revoked.as_deref().unwrap_or_default();
    match (&policy.credential_set, policy.mappings.is_some()) {
        (None, _) if mappings.is_empty() => out.push(problem(
            codes::INVALID_VALUE,
            p.clone(),
            "a client_cert policy takes exactly one of mappings and credential_set; neither is set",
        )),
        (Some(_), true) => out.push(problem(
            codes::INVALID_VALUE,
            p.clone(),
            "a client_cert policy takes exactly one of mappings and credential_set; both are set",
        )),
        _ => {}
    }
    if policy.credential_set.is_some() && policy.revoked.is_some() {
        out.push(problem(
            codes::INVALID_VALUE,
            p.clone(),
            "revoked cannot be combined with credential_set: the revocations of a key set live in the set",
        ));
    }
    count(&mut out, format!("{p}/mappings"), mappings.len(), 0);
    count(&mut out, format!("{p}/revoked"), revoked.len(), 0);
    let mut seen = std::collections::HashSet::new();
    for (i, row) in mappings.iter().enumerate() {
        let rp = format!("{p}/mappings/{i}");
        let fields = [
            ("san_uri", row.san_uri.as_deref()),
            ("san_dns", row.san_dns.as_deref()),
            ("spki_sha256", row.spki_sha256.as_deref()),
        ];
        let set: Vec<(&str, &str)> = fields
            .iter()
            .filter_map(|(name, v)| v.map(|v| (*name, v)))
            .collect();
        if set.len() != 1 {
            out.push(problem(
                codes::INVALID_VALUE,
                rp.clone(),
                "a mapping takes exactly one of san_uri, san_dns and spki_sha256",
            ));
        }
        for (name, value) in &set {
            let ok = match *name {
                "san_uri" => is_san_uri(value),
                "san_dns" => is_san_dns_name(value),
                _ => is_hex64(value),
            };
            if !ok {
                let what = match *name {
                    "san_uri" => "a URI of at most 512 visible ASCII characters, with a scheme",
                    "san_dns" => "a lower-case DNS name without a wildcard",
                    _ => "64 lower-case hexadecimal characters",
                };
                out.push(problem(
                    codes::INVALID_VALUE,
                    format!("{rp}/{name}"),
                    &format!("must be {what}"),
                ));
            }
            if !seen.insert((*name, value.to_string())) {
                out.push(problem(
                    codes::SCHEMA_VIOLATION,
                    format!("{rp}/{name}"),
                    "items must be unique",
                ));
            }
        }
        if !is_consumer_id(&row.consumer) {
            out.push(problem(
                codes::INVALID_VALUE,
                format!("{rp}/consumer"),
                "a consumer id is lower-case letters, digits and `-`, at most 63 characters",
            ));
        }
        if let Some(tenant) = &row.tenant
            && !is_slug(tenant)
        {
            out.push(problem(
                codes::INVALID_VALUE,
                format!("{rp}/tenant"),
                "a tenant is a lowercase slug (a-z, 0-9, `-`, at most 63 characters)",
            ));
        }
        for (name, list) in [("scopes", &row.scopes), ("roles", &row.roles)] {
            if list.len() > MAX_MAPPING_VALUES {
                out.push(problem(
                    codes::SCHEMA_VIOLATION,
                    format!("{rp}/{name}"),
                    "must contain at most 8 item(s)",
                ));
            }
            for (k, value) in list.iter().enumerate() {
                if !is_value(value) {
                    out.push(problem(
                        codes::SCHEMA_VIOLATION,
                        format!("{rp}/{name}/{k}"),
                        "must be 1 to 32 visible ASCII characters without spaces",
                    ));
                }
            }
        }
    }
    let mut seen = std::collections::HashSet::new();
    for (i, row) in revoked.iter().enumerate() {
        let rp = format!("{p}/revoked/{i}");
        let set: Vec<(&str, &str)> = [
            ("cert_sha256", row.cert_sha256.as_deref()),
            ("spki_sha256", row.spki_sha256.as_deref()),
        ]
        .into_iter()
        .filter_map(|(name, v)| v.map(|v| (name, v)))
        .collect();
        if set.len() != 1 {
            out.push(problem(
                codes::INVALID_VALUE,
                rp.clone(),
                "a revocation takes exactly one of cert_sha256 and spki_sha256",
            ));
        }
        for (name, value) in set {
            if !is_hex64(value) {
                out.push(problem(
                    codes::INVALID_VALUE,
                    format!("{rp}/{name}"),
                    "must be 64 lower-case hexadecimal characters",
                ));
            }
            if !seen.insert((name, value.to_string())) {
                out.push(problem(
                    codes::SCHEMA_VIOLATION,
                    format!("{rp}/{name}"),
                    "items must be unique",
                ));
            }
        }
    }
    out
}

/// A listener's `client_auth` with its defaults resolved.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledClientAuth {
    pub mode: ClientAuthMode,
    pub ca: CaSourceOwned,
    /// 1 to 8.
    pub max_chain_depth: u8,
}

/// [`CaSource`] without the borrow.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CaSourceOwned {
    File(String),
    Ref(String),
}

impl CompiledClientAuth {
    /// `None` when the block has no usable source (the structure check has
    /// already reported that).
    pub(crate) fn from_config(auth: &ClientAuth) -> Option<Self> {
        let ca = match auth.ca_source()? {
            CaSource::File(path) => CaSourceOwned::File(path.to_string()),
            CaSource::Ref(id) => CaSourceOwned::Ref(id.to_string()),
        };
        Some(Self {
            mode: auth.mode(),
            ca,
            max_chain_depth: auth.max_chain_depth().clamp(1, 8) as u8,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_value_grammars() {
        assert!(is_hex64(&"a0".repeat(32)));
        assert!(!is_hex64(&"A0".repeat(32)));
        assert!(!is_hex64("abc"));
        assert!(is_san_uri("spiffe://example.org/partner/acme"));
        assert!(!is_san_uri("no-scheme"));
        assert!(!is_san_uri("spiffe:"));
        assert!(!is_san_uri("spiffe://a b"));
        assert!(is_san_dns_name("partner.example.org"));
        assert!(!is_san_dns_name("*.example.org"));
        assert!(!is_san_dns_name("Partner.example.org"));
        assert!(!is_san_dns_name("a..b"));
        assert!(!is_san_dns_name("a.b."));
        assert!(!is_san_dns_name("-a.b"));
    }
}
