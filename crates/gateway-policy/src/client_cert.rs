//! The `client_cert` policy (spec 8): what the listener's TLS handshake
//! found in the client's certificate, and the decision that maps it to a
//! consumer. No TLS code lives here: the runtime reads the certificate once
//! per connection, builds a [`ClientCertInfo`] and hands it in with every
//! request on that connection.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use gateway_config::{ClientCertPolicy, DEFAULT_TENANT};

use crate::identity::{AuthMethod, Identity};

/// Most URI and most DNS subject alternative names one certificate may carry.
/// A certificate with more is refused when it is read (fail closed).
pub const MAX_SANS: usize = 16;

/// Why a certificate did not authenticate the request. Each value is the
/// `reason` of the access log and of the `auth_rejections_total` metric.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ClientCertReason {
    /// The connection presented no certificate.
    Missing,
    /// A verified certificate that no mapping row names.
    Unmapped,
    /// A verified certificate that rows of two different consumers name.
    Ambiguous,
    /// `not_after` has passed (checked on every request).
    Expired,
    /// The certificate or its key is on the policy's `revoked` list.
    Revoked,
    /// Verified under a trust bundle that is no longer the listener's.
    Untrusted,
    /// A certificate that could not be read safely (too many SANs, an
    /// unreadable field).
    Malformed,
}

impl ClientCertReason {
    pub fn as_str(self) -> &'static str {
        match self {
            ClientCertReason::Missing => "missing",
            ClientCertReason::Unmapped => "unmapped",
            ClientCertReason::Ambiguous => "ambiguous",
            ClientCertReason::Expired => "expired",
            ClientCertReason::Revoked => "revoked",
            ClientCertReason::Untrusted => "untrusted",
            ClientCertReason::Malformed => "malformed",
        }
    }
}

/// The generation of the listener's trust bundle a certificate was verified
/// under, and the listener's generation now (a counter the runtime owns and
/// shares). A connection that outlives the removal of its CA sees the two
/// differ on its next request.
#[derive(Debug, Clone)]
pub struct TrustStamp {
    pub verified_under: u64,
    pub current: Arc<AtomicU64>,
}

impl TrustStamp {
    /// One atomic load.
    pub fn is_current(&self) -> bool {
        self.current.load(Ordering::Acquire) == self.verified_under
    }
}

/// Two stamps are equal when they were taken under the same generation.
impl PartialEq for TrustStamp {
    fn eq(&self, other: &Self) -> bool {
        self.verified_under == other.verified_under
    }
}

impl Eq for TrustStamp {}

/// What the handshake of one connection found. Built once per connection.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ClientCertInfo {
    /// SHA-256 of the certificate's DER form, 64 lower-case hex characters.
    pub cert_sha256: String,
    /// SHA-256 of its SubjectPublicKeyInfo, 64 lower-case hex characters.
    pub spki_sha256: String,
    /// URI subject alternative names, at most [`MAX_SANS`].
    pub san_uris: Vec<String>,
    /// DNS subject alternative names, lower-cased, at most [`MAX_SANS`].
    pub san_dns: Vec<String>,
    /// `notAfter` as seconds since the Unix epoch.
    pub not_after_unix: i64,
    pub trust: TrustStamp,
}

/// What the connection of a request offers, or why it offers nothing usable.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ClientCertEvidence {
    Verified(ClientCertInfo),
    Refused(ClientCertReason),
}

impl ClientCertEvidence {
    /// Whether the verification of this connection still stands. Every
    /// request of a connection that carries evidence is asked, on every
    /// route and whatever policies the route binds (spec 8.5): a certificate
    /// verified under a trust bundle that has since lost a CA, or a handshake
    /// that finished without a verification that can be trusted, is
    /// `Untrusted`. Any other refusal (unmapped, expired, malformed, ...) is
    /// the business of the route's own `client_cert` policy and passes here.
    pub fn trust_standing(&self) -> Result<(), ClientCertReason> {
        match self {
            ClientCertEvidence::Verified(info) if !info.trust.is_current() => {
                Err(ClientCertReason::Untrusted)
            }
            ClientCertEvidence::Refused(ClientCertReason::Untrusted) => {
                Err(ClientCertReason::Untrusted)
            }
            _ => Ok(()),
        }
    }
}

/// The kinds of mapping row, strongest first (spec 8.3: SPKI pin, then SAN
/// URI, then SAN DNS).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Strength {
    Spki,
    Uri,
    Dns,
}

#[derive(Debug, Clone)]
struct Row {
    strength: Strength,
    /// `client_cert:<consumer>`.
    consumer: Arc<str>,
    tenant: Arc<str>,
    scopes: Arc<[String]>,
    roles: Arc<[String]>,
}

/// A `client_cert` policy ready to evaluate: the mapping rows indexed by the
/// value they match, and the revoked fingerprints.
#[derive(Debug, Clone)]
pub struct ClientCertRules {
    rows: Vec<Row>,
    by_spki: HashMap<String, Vec<usize>>,
    by_uri: HashMap<String, Vec<usize>>,
    by_dns: HashMap<String, Vec<usize>>,
    revoked_certs: HashSet<String>,
    revoked_spki: HashSet<String>,
    forward: bool,
}

fn sorted(values: &[String]) -> Arc<[String]> {
    let mut v = values.to_vec();
    v.sort_unstable();
    v.dedup();
    v.into()
}

impl ClientCertRules {
    pub fn from_config(policy: &ClientCertPolicy) -> Self {
        let mut rules = Self {
            rows: Vec::with_capacity(policy.mappings.len()),
            by_spki: HashMap::new(),
            by_uri: HashMap::new(),
            by_dns: HashMap::new(),
            revoked_certs: HashSet::new(),
            revoked_spki: HashSet::new(),
            forward: policy
                .identity
                .as_ref()
                .and_then(|i| i.forward)
                .unwrap_or(false),
        };
        for mapping in &policy.mappings {
            let strength_and_key = match (&mapping.spki_sha256, &mapping.san_uri, &mapping.san_dns)
            {
                (Some(key), None, None) => (Strength::Spki, key),
                (None, Some(key), None) => (Strength::Uri, key),
                (None, None, Some(key)) => (Strength::Dns, key),
                // The structure check refuses a row without exactly one key.
                _ => continue,
            };
            let index = rules.rows.len();
            rules.rows.push(Row {
                strength: strength_and_key.0,
                consumer: Arc::from(format!(
                    "{}:{}",
                    AuthMethod::ClientCert.as_str(),
                    mapping.consumer
                )),
                tenant: Arc::from(mapping.tenant.as_deref().unwrap_or(DEFAULT_TENANT)),
                scopes: sorted(&mapping.scopes),
                roles: sorted(&mapping.roles),
            });
            let table = match strength_and_key.0 {
                Strength::Spki => &mut rules.by_spki,
                Strength::Uri => &mut rules.by_uri,
                Strength::Dns => &mut rules.by_dns,
            };
            table
                .entry(strength_and_key.1.clone())
                .or_default()
                .push(index);
        }
        for revoked in &policy.revoked {
            if let Some(hash) = &revoked.cert_sha256 {
                rules.revoked_certs.insert(hash.clone());
            }
            if let Some(hash) = &revoked.spki_sha256 {
                rules.revoked_spki.insert(hash.clone());
            }
        }
        rules
    }

    /// The identity of the request, or the reason it has none.
    ///
    /// `now_unix` is the wall clock in seconds. Order of the checks: trust,
    /// expiry, revocation, mapping. A certificate that is expired and
    /// revoked is reported as expired.
    pub fn authenticate(
        &self,
        policy_id: &str,
        evidence: Option<&ClientCertEvidence>,
        now_unix: i64,
    ) -> Result<Identity, ClientCertReason> {
        let info = match evidence {
            None => return Err(ClientCertReason::Missing),
            Some(ClientCertEvidence::Refused(reason)) => return Err(*reason),
            Some(ClientCertEvidence::Verified(info)) => info,
        };
        if !info.trust.is_current() {
            return Err(ClientCertReason::Untrusted);
        }
        // The listener refuses such a certificate when it is read; the bound
        // holds here too, so a looser listener cannot map an oversized one.
        if info.san_uris.len() > MAX_SANS || info.san_dns.len() > MAX_SANS {
            return Err(ClientCertReason::Malformed);
        }
        if now_unix >= info.not_after_unix {
            return Err(ClientCertReason::Expired);
        }
        if self.revoked_certs.contains(&info.cert_sha256)
            || self.revoked_spki.contains(&info.spki_sha256)
        {
            return Err(ClientCertReason::Revoked);
        }
        let row = self.resolve(info)?;
        // `cert_sha256` is 64 hex characters by construction; the first 16
        // name the certificate in logs without being the whole fingerprint.
        let prefix = info.cert_sha256.get(..16).unwrap_or(&info.cert_sha256);
        Ok(Identity {
            policy_id: policy_id.to_string(),
            method: AuthMethod::ClientCert,
            subject: prefix.to_string(),
            consumer: Some(Arc::clone(&row.consumer)),
            tenant: Arc::clone(&row.tenant),
            scopes: Arc::clone(&row.scopes),
            roles: Arc::clone(&row.roles),
            claims: Arc::from(Vec::new()),
            credential_id: Some(Arc::from(
                info.cert_sha256.get(..8).unwrap_or(&info.cert_sha256),
            )),
            forward: self.forward,
            forward_credential: true,
        })
    }

    /// Collects every row the certificate matches, across the three kinds.
    /// Rows of two different consumers are `Ambiguous`; otherwise the
    /// strongest row (ties: the earlier row of the document) supplies the
    /// tenant, scopes and roles.
    fn resolve(&self, info: &ClientCertInfo) -> Result<&Row, ClientCertReason> {
        let mut found: Vec<usize> = Vec::new();
        if let Some(rows) = self.by_spki.get(&info.spki_sha256) {
            found.extend(rows);
        }
        for uri in &info.san_uris {
            if let Some(rows) = self.by_uri.get(uri) {
                found.extend(rows);
            }
        }
        for dns in &info.san_dns {
            if let Some(rows) = self.by_dns.get(dns) {
                found.extend(rows);
            }
        }
        found.sort_unstable();
        found.dedup();
        let Some(&first) = found.first() else {
            return Err(ClientCertReason::Unmapped);
        };
        let consumer = &self.rows[first].consumer;
        if found.iter().any(|&i| self.rows[i].consumer != *consumer) {
            return Err(ClientCertReason::Ambiguous);
        }
        found
            .iter()
            .map(|&i| &self.rows[i])
            .min_by_key(|row| row.strength)
            .ok_or(ClientCertReason::Unmapped)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const CERT: &str = "aaaaaaaaaaaaaaaabbbbbbbbbbbbbbbbccccccccccccccccdddddddddddddddd";
    const KEY: &str = "1111111111111111222222222222222233333333333333334444444444444444";
    const OTHER: &str = "9999999999999999888888888888888877777777777777776666666666666666";

    fn rules(value: serde_json::Value) -> ClientCertRules {
        let policy: ClientCertPolicy = serde_json::from_value(value).expect("a policy");
        ClientCertRules::from_config(&policy)
    }

    fn info() -> ClientCertInfo {
        ClientCertInfo {
            cert_sha256: CERT.into(),
            spki_sha256: KEY.into(),
            san_uris: vec!["spiffe://acme/orders".into()],
            san_dns: vec!["orders.acme.test".into()],
            not_after_unix: 2_000,
            trust: TrustStamp {
                verified_under: 7,
                current: Arc::new(AtomicU64::new(7)),
            },
        }
    }

    fn verified(info: ClientCertInfo) -> Option<ClientCertEvidence> {
        Some(ClientCertEvidence::Verified(info))
    }

    fn check(rules: &ClientCertRules, info: ClientCertInfo) -> Result<Identity, ClientCertReason> {
        rules.authenticate("mtls", verified(info).as_ref(), 1_000)
    }

    fn by_uri() -> ClientCertRules {
        rules(json!({"id": "mtls", "mappings": [
            {"san_uri": "spiffe://acme/orders", "consumer": "orders", "tenant": "acme",
             "scopes": ["orders:read", "a"], "roles": ["ops"]}
        ]}))
    }

    #[test]
    fn a_mapped_certificate_has_the_identity_of_its_row() {
        let identity = check(&by_uri(), info()).expect("mapped");
        assert_eq!(identity.method, AuthMethod::ClientCert);
        assert_eq!(identity.consumer.as_deref(), Some("client_cert:orders"));
        assert_eq!(&*identity.tenant, "acme");
        assert_eq!(
            &*identity.scopes,
            &["a".to_string(), "orders:read".to_string()]
        );
        assert_eq!(&*identity.roles, &["ops".to_string()]);
        assert_eq!(identity.subject, "aaaaaaaaaaaaaaaa");
        assert_eq!(identity.credential_id.as_deref(), Some("aaaaaaaa"));
        assert!(identity.forward_credential);
        assert!(!identity.forward);
    }

    #[test]
    fn no_evidence_and_refused_evidence_have_their_own_reasons() {
        let r = by_uri();
        assert_eq!(
            r.authenticate("mtls", None, 1_000).unwrap_err(),
            ClientCertReason::Missing
        );
        let refused = Some(ClientCertEvidence::Refused(ClientCertReason::Malformed));
        assert_eq!(
            r.authenticate("mtls", refused.as_ref(), 1_000).unwrap_err(),
            ClientCertReason::Malformed
        );
    }

    #[test]
    fn a_certificate_without_a_row_is_unmapped() {
        let mut other = info();
        other.san_uris = vec!["spiffe://acme/other".into()];
        assert_eq!(
            check(&by_uri(), other).unwrap_err(),
            ClientCertReason::Unmapped
        );
    }

    #[test]
    fn a_certificate_with_more_names_than_the_bound_is_malformed() {
        let r = by_uri();
        let mut cert = info();
        cert.san_dns = (0..=MAX_SANS).map(|i| format!("h{i}.acme.test")).collect();
        assert_eq!(check(&r, cert).unwrap_err(), ClientCertReason::Malformed);
        let mut at_bound = info();
        at_bound.san_dns = (0..MAX_SANS).map(|i| format!("h{i}.acme.test")).collect();
        assert!(check(&r, at_bound).is_ok());
    }

    #[test]
    fn expired_beats_revoked_and_a_stale_stamp_beats_expiry() {
        let revoked = rules(json!({"id": "mtls", "revoked": [{"cert_sha256": CERT}],
            "mappings": [{"san_uri": "spiffe://acme/orders", "consumer": "orders"}]}));
        let mut cert = info();
        cert.not_after_unix = 1_000;
        assert_eq!(
            check(&revoked, cert.clone()).unwrap_err(),
            ClientCertReason::Expired
        );
        cert.trust
            .current
            .store(8, std::sync::atomic::Ordering::Release);
        assert_eq!(
            check(&revoked, cert).unwrap_err(),
            ClientCertReason::Untrusted
        );
    }

    #[test]
    fn expiry_is_checked_at_the_second_it_passes() {
        let r = by_uri();
        let mut cert = info();
        cert.not_after_unix = 1_000;
        assert_eq!(
            check(&r, cert.clone()).unwrap_err(),
            ClientCertReason::Expired
        );
        cert.not_after_unix = 1_001;
        assert!(check(&r, cert).is_ok());
    }

    #[test]
    fn a_certificate_verified_under_an_older_trust_bundle_is_untrusted() {
        let cert = info();
        cert.trust.current.store(8, Ordering::Release);
        assert_eq!(
            check(&by_uri(), cert).unwrap_err(),
            ClientCertReason::Untrusted
        );
    }

    #[test]
    fn a_connection_stands_until_its_trust_bundle_loses_a_ca() {
        let cert = info();
        let evidence = ClientCertEvidence::Verified(cert.clone());
        assert_eq!(evidence.trust_standing(), Ok(()));
        // The stamp shares its counter with the clone held by the evidence.
        cert.trust.current.store(8, Ordering::Release);
        assert_eq!(evidence.trust_standing(), Err(ClientCertReason::Untrusted));
    }

    #[test]
    fn only_an_untrusted_refusal_ends_the_standing_of_a_connection() {
        for reason in [
            ClientCertReason::Missing,
            ClientCertReason::Unmapped,
            ClientCertReason::Ambiguous,
            ClientCertReason::Expired,
            ClientCertReason::Revoked,
            ClientCertReason::Malformed,
        ] {
            assert_eq!(
                ClientCertEvidence::Refused(reason).trust_standing(),
                Ok(()),
                "{reason:?}"
            );
        }
        assert_eq!(
            ClientCertEvidence::Refused(ClientCertReason::Untrusted).trust_standing(),
            Err(ClientCertReason::Untrusted)
        );
    }

    #[test]
    fn revocation_by_certificate_and_by_key() {
        let base = |revoked: serde_json::Value| {
            rules(json!({"id": "mtls", "revoked": [revoked], "mappings": [
                {"san_uri": "spiffe://acme/orders", "consumer": "orders"}]}))
        };
        let by_cert = base(json!({"cert_sha256": CERT}));
        assert_eq!(
            check(&by_cert, info()).unwrap_err(),
            ClientCertReason::Revoked
        );
        let by_key = base(json!({"spki_sha256": KEY}));
        let mut renewed = info();
        renewed.cert_sha256 = OTHER.into();
        assert_eq!(
            check(&by_key, renewed).unwrap_err(),
            ClientCertReason::Revoked
        );
        let elsewhere = base(json!({"cert_sha256": OTHER}));
        assert!(check(&elsewhere, info()).is_ok());
    }

    #[test]
    fn two_rows_of_different_consumers_are_ambiguous() {
        let r = rules(json!({"id": "mtls", "mappings": [
            {"san_uri": "spiffe://acme/orders", "consumer": "orders"},
            {"san_dns": "orders.acme.test", "consumer": "billing"}]}));
        assert_eq!(check(&r, info()).unwrap_err(), ClientCertReason::Ambiguous);
    }

    #[test]
    fn rows_of_one_consumer_agree_and_the_strongest_kind_gives_the_attributes() {
        let r = rules(json!({"id": "mtls", "mappings": [
            {"san_dns": "orders.acme.test", "consumer": "orders", "tenant": "weak"},
            {"san_uri": "spiffe://acme/orders", "consumer": "orders", "tenant": "mid"},
            {"spki_sha256": KEY, "consumer": "orders", "tenant": "strong"}]}));
        let identity = check(&r, info()).expect("one consumer");
        assert_eq!(&*identity.tenant, "strong");
        // Without the pin the URI row is the strongest.
        let mut other = info();
        other.spki_sha256 = OTHER.into();
        assert_eq!(&*check(&r, other).expect("one consumer").tenant, "mid");
    }

    #[test]
    fn the_tenant_defaults_and_forwarding_follows_the_policy() {
        let r = rules(json!({"id": "mtls", "identity": {"forward": true},
            "mappings": [{"spki_sha256": KEY, "consumer": "orders"}]}));
        let identity = check(&r, info()).expect("mapped");
        assert_eq!(&*identity.tenant, DEFAULT_TENANT);
        assert!(identity.forward);
    }

    #[test]
    fn a_dns_name_matches_exactly_and_only_in_lower_case_form() {
        let r = rules(json!({"id": "mtls", "mappings": [
            {"san_dns": "orders.acme.test", "consumer": "orders"}]}));
        let mut cert = info();
        cert.san_uris.clear();
        assert!(check(&r, cert.clone()).is_ok());
        cert.san_dns = vec!["api.orders.acme.test".into()];
        assert_eq!(check(&r, cert).unwrap_err(), ClientCertReason::Unmapped);
    }
}
