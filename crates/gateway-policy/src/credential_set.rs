//! The data of one credential set (an API key set) and the messages that
//! change it: a full set and a delta (credentials design §5.2).
//!
//! Pure data and rules, no I/O: the registry (`registry.rs`) holds the live
//! copy and the fence, `gateway-distribution` converts the wire messages.

use std::collections::{BTreeMap, HashMap};
use std::fmt;
use std::sync::Arc;

use openssl::hash::{MessageDigest, hash};
use openssl::pkey::{PKey, Private};
use zeroize::Zeroize;

use crate::api_key::{LookupId, MAC_BYTES, hmac_key, lookup_text};

pub const MAX_CONSUMERS: usize = 1_000;
/// Credentials plus tombstones.
pub const MAX_CREDENTIALS: usize = 10_000;
pub const MAX_KEY_VERSIONS: usize = 8;
pub const MAX_CREDENTIALS_PER_CONSUMER: usize = 10;
pub const MAX_SCOPES: usize = 8;
pub const MAX_VALUE_BYTES: usize = 32;
/// A verifier key is 32 random bytes.
pub const VERIFIER_KEY_BYTES: usize = 32;
pub const MAX_CLAIM_BYTES: usize = 512;
/// The latest `expires_at` or tombstone `until` accepted (9999-12-31T23:59:59Z,
/// 12 digits). The spec bounds real expiries to at most 1,830 days ahead; this
/// bound only keeps the persisted fence file within its size cap.
pub const MAX_EXPIRY_UNIX: i64 = 253_402_300_799;
/// The digest of a set, a corruption check and not an authenticator.
pub type Digest = [u8; 32];

/// Why a message was refused. `code` is the wire code of the NACK.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Nack {
    BaseMismatch,
    SetInvalid(&'static str),
    GenerationConflict,
    EpochStale,
    TooLarge,
    /// The fence file could not be written; the message is retried.
    NotReady,
}

impl Nack {
    pub fn code(self) -> &'static str {
        match self {
            Nack::BaseMismatch => "CREDENTIAL_BASE_MISMATCH",
            Nack::SetInvalid(_) => "CREDENTIAL_SET_INVALID",
            Nack::GenerationConflict => "GENERATION_CONFLICT",
            Nack::EpochStale => "EPOCH_STALE",
            Nack::TooLarge => "CREDENTIAL_SET_TOO_LARGE",
            Nack::NotReady => "NOT_READY",
        }
    }

    /// A fixed explanation: it never carries a value of the set.
    pub fn detail(self) -> &'static str {
        match self {
            Nack::SetInvalid(why) => why,
            Nack::BaseMismatch => "the delta base is not what the node holds",
            Nack::GenerationConflict => "the generation is not newer than the one held",
            Nack::EpochStale => "the epoch is older than the one held",
            Nack::TooLarge => "the set is over its limits",
            Nack::NotReady => "the credential state could not be persisted",
        }
    }
}

/// The principal of a key set.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConsumerRecord {
    pub id: Arc<str>,
    pub tenant: Arc<str>,
    pub scopes: Arc<[String]>,
    pub roles: Arc<[String]>,
    /// `api_key:<id>`, built once so a request clones a pointer.
    pub qualified: Arc<str>,
}

impl ConsumerRecord {
    /// Scopes and roles are sorted and made unique here, whatever the sender
    /// did: the authorization policy searches them in order, and a list that
    /// is not in order would let a `deny` rule miss. The digest is taken over
    /// the same sorted lists, so a sender that did not sort fails the digest
    /// check and its set is refused.
    pub fn new(id: &str, tenant: &str, mut scopes: Vec<String>, mut roles: Vec<String>) -> Self {
        for list in [&mut scopes, &mut roles] {
            list.sort();
            list.dedup();
        }
        Self {
            id: Arc::from(id),
            tenant: Arc::from(tenant),
            scopes: Arc::from(scopes),
            roles: Arc::from(roles),
            qualified: Arc::from(format!("api_key:{id}")),
        }
    }

    fn check(&self) -> Result<(), Nack> {
        if !crate::identity::is_consumer_id(&self.id) || !crate::identity::is_slug(&self.tenant) {
            return Err(Nack::SetInvalid("consumer id or tenant is not a slug"));
        }
        let mut total = 0;
        for list in [&self.scopes, &self.roles] {
            if list.len() > MAX_SCOPES {
                return Err(Nack::SetInvalid("too many scopes or roles"));
            }
            for value in list.iter() {
                let ok = !value.is_empty()
                    && value.len() <= MAX_VALUE_BYTES
                    && value.bytes().all(|b| b.is_ascii_graphic());
                if !ok {
                    return Err(Nack::SetInvalid("scope or role is not visible ASCII"));
                }
                total += value.len();
            }
        }
        if total > MAX_CLAIM_BYTES {
            return Err(Nack::SetInvalid("scopes and roles are over 512 bytes"));
        }
        Ok(())
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CredentialRecord {
    pub lookup_id: LookupId,
    pub vk_version: u32,
    pub mac: [u8; MAC_BYTES],
    pub consumer: Arc<str>,
    pub expires_at: i64,
}

/// A verifier key, held as the HMAC key object a request uses and the SHA-256
/// of the raw bytes (what the set digest sees). The raw bytes are cleared when
/// the object is built and are never kept. It never prints.
#[derive(Clone)]
pub struct VerifierKey {
    pub version: u32,
    pkey: PKey<Private>,
    sha256: Digest,
}

impl VerifierKey {
    /// Consumes the raw key bytes: they are cleared before this returns, on
    /// every path. Any length other than 32 bytes is refused.
    pub fn new(version: u32, mut raw: Vec<u8>) -> Result<Self, Nack> {
        if raw.len() != VERIFIER_KEY_BYTES {
            raw.zeroize();
            return Err(Nack::SetInvalid("a verifier key is not 32 bytes"));
        }
        let key = hmac_key(&raw);
        let sha256 = hash_of(&raw);
        raw.zeroize();
        let pkey = key.ok_or(Nack::SetInvalid("a verifier key is unusable"))?;
        Ok(Self {
            version,
            pkey,
            sha256,
        })
    }

    /// The HMAC key for `api_key::mac_with`.
    pub fn hmac(&self) -> &PKey<Private> {
        &self.pkey
    }
}

impl PartialEq for VerifierKey {
    fn eq(&self, other: &Self) -> bool {
        self.version == other.version && self.sha256 == other.sha256
    }
}

impl Eq for VerifierKey {}

impl fmt::Debug for VerifierKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("VerifierKey")
            .field("version", &self.version)
            .finish_non_exhaustive()
    }
}

/// Everything one key set says at one generation.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SetData {
    pub consumers: BTreeMap<Arc<str>, ConsumerRecord>,
    pub credentials: HashMap<LookupId, CredentialRecord>,
    /// Revoked ids and the time their credential would have expired.
    pub tombstones: HashMap<LookupId, i64>,
    pub keys: BTreeMap<u32, VerifierKey>,
}

impl SetData {
    /// Drops what expired at `as_of`: an expired credential verifies as
    /// nothing, and an expired tombstone has nothing left to refuse.
    pub fn prune(&mut self, as_of: i64) {
        self.credentials.retain(|_, c| c.expires_at > as_of);
        self.tombstones.retain(|_, until| *until > as_of);
    }

    pub fn validate(&self) -> Result<(), Nack> {
        // Credentials and tombstones are counted together; the caller has
        // pruned what expired, so what is left of a consumer is active.
        if self.consumers.len() > MAX_CONSUMERS
            || self.credentials.len() + self.tombstones.len() > MAX_CREDENTIALS
            || self.keys.len() > MAX_KEY_VERSIONS
        {
            return Err(Nack::TooLarge);
        }
        let in_range = |t: i64| (0..=MAX_EXPIRY_UNIX).contains(&t);
        if !self.credentials.values().all(|c| in_range(c.expires_at))
            || !self.tombstones.values().all(|until| in_range(*until))
        {
            return Err(Nack::SetInvalid("an expiry is out of range"));
        }
        for consumer in self.consumers.values() {
            consumer.check()?;
        }
        let mut per_consumer: HashMap<&str, usize> = HashMap::new();
        for credential in self.credentials.values() {
            let held = per_consumer.entry(&credential.consumer).or_default();
            *held += 1;
            if *held > MAX_CREDENTIALS_PER_CONSUMER {
                return Err(Nack::SetInvalid("a consumer holds too many credentials"));
            }
            if !self.consumers.contains_key(&credential.consumer) {
                return Err(Nack::SetInvalid("a credential names an unknown consumer"));
            }
            if !self.keys.contains_key(&credential.vk_version) {
                return Err(Nack::SetInvalid(
                    "a credential names an unknown verifier key",
                ));
            }
            if self.tombstones.contains_key(&credential.lookup_id) {
                return Err(Nack::SetInvalid("an id is both active and revoked"));
            }
        }
        Ok(())
    }

    /// SHA-256 over a canonical, sorted text of the set: independent of the
    /// order a message listed things in and of the epoch and generation. The
    /// verifier keys enter as their own SHA-256, never as the key. Every
    /// scope and role is written as `<byte length>:<text>`, so no choice of
    /// values can make two different lists read the same.
    pub fn digest(&self) -> Digest {
        let mut text = String::from("zaaf-credential-set-v1\n");
        for c in self.consumers.values() {
            text.push_str(&format!(
                "c {} {} {} {}\n",
                c.id,
                c.tenant,
                join(&c.scopes),
                join(&c.roles)
            ));
        }
        for k in self.keys.values() {
            text.push_str(&format!("k {} {}\n", k.version, hex(&k.sha256)));
        }
        let mut credentials: Vec<&CredentialRecord> = self.credentials.values().collect();
        credentials.sort_by_key(|c| c.lookup_id);
        for c in credentials {
            text.push_str(&format!(
                "m {} {} {} {} {}\n",
                lookup_text(&c.lookup_id),
                c.vk_version,
                hex(&c.mac),
                c.consumer,
                c.expires_at
            ));
        }
        let mut tombstones: Vec<_> = self.tombstones.iter().collect();
        tombstones.sort();
        for (id, until) in tombstones {
            text.push_str(&format!("t {} {}\n", lookup_text(id), until));
        }
        hash_of(text.as_bytes())
    }
}

fn hash_of(bytes: &[u8]) -> Digest {
    let out = hash(MessageDigest::sha256(), bytes).expect("sha256");
    let mut digest = [0u8; 32];
    digest.copy_from_slice(&out);
    digest
}

/// `-` for no values, else `<len>:<value>` items joined by commas.
fn join(values: &[String]) -> String {
    if values.is_empty() {
        return "-".to_string();
    }
    let items: Vec<String> = values.iter().map(|v| format!("{}:{v}", v.len())).collect();
    items.join(",")
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// A full set: the baseline and the resync message.
#[derive(Debug, Clone)]
pub struct FullSet {
    pub epoch: u64,
    pub generation: u64,
    pub issued_at: i64,
    pub data: SetData,
    pub content_sha256: Digest,
}

/// The changes from `base_generation` to `generation`.
#[derive(Debug, Clone, Default)]
pub struct Delta {
    pub epoch: u64,
    pub base_generation: u64,
    pub generation: u64,
    pub issued_at: i64,
    pub upsert_consumers: Vec<ConsumerRecord>,
    pub remove_consumers: Vec<Arc<str>>,
    pub upsert_credentials: Vec<CredentialRecord>,
    pub remove_credentials: Vec<LookupId>,
    pub revoked: Vec<(LookupId, i64)>,
    pub add_keys: Vec<VerifierKey>,
    pub retire_keys: Vec<u32>,
    pub result_sha256: Digest,
}

impl Delta {
    /// The set this delta produces from `base`, before the digest check.
    pub fn apply_to(&self, base: &SetData) -> Result<SetData, Nack> {
        let mut data = base.clone();
        let upserted: Vec<&Arc<str>> = self.upsert_consumers.iter().map(|c| &c.id).collect();
        if self
            .remove_consumers
            .iter()
            .any(|id| upserted.contains(&id))
        {
            return Err(Nack::SetInvalid("a consumer is both upserted and removed"));
        }
        for id in &self.remove_credentials {
            data.credentials.remove(id);
        }
        for (id, until) in &self.revoked {
            data.credentials.remove(id);
            data.tombstones.insert(*id, *until);
        }
        for credential in &self.upsert_credentials {
            data.credentials
                .insert(credential.lookup_id, credential.clone());
        }
        for id in &self.remove_consumers {
            data.consumers.remove(id);
        }
        for consumer in &self.upsert_consumers {
            data.consumers
                .insert(Arc::clone(&consumer.id), consumer.clone());
        }
        for key in &self.add_keys {
            data.keys.insert(key.version, key.clone());
        }
        for version in &self.retire_keys {
            data.keys.remove(version);
        }
        data.prune(self.issued_at);
        Ok(data)
    }

    pub fn operations(&self) -> usize {
        self.upsert_consumers.len()
            + self.remove_consumers.len()
            + self.upsert_credentials.len()
            + self.remove_credentials.len()
            + self.revoked.len()
            + self.add_keys.len()
            + self.retire_keys.len()
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    pub(crate) fn consumer(id: &str) -> ConsumerRecord {
        ConsumerRecord::new(id, "default", vec!["orders:read".to_string()], Vec::new())
    }

    pub(crate) fn credential(n: u8, consumer: &str, expires_at: i64) -> CredentialRecord {
        CredentialRecord {
            lookup_id: [n; 10],
            vk_version: 1,
            mac: [n; 32],
            consumer: Arc::from(consumer),
            expires_at,
        }
    }

    pub(crate) fn sample() -> SetData {
        let mut data = SetData::default();
        data.consumers.insert(Arc::from("acme"), consumer("acme"));
        data.keys
            .insert(1, VerifierKey::new(1, vec![7u8; 32]).unwrap());
        for n in 1..=3u8 {
            data.credentials
                .insert([n; 10], credential(n, "acme", 2_000));
        }
        data.tombstones.insert([9; 10], 3_000);
        data
    }

    #[test]
    fn the_digest_ignores_insertion_order_and_sees_every_field() {
        let a = sample();
        let mut b = SetData::default();
        for n in (1..=3u8).rev() {
            b.credentials.insert([n; 10], credential(n, "acme", 2_000));
        }
        b.tombstones.insert([9; 10], 3_000);
        b.keys = a.keys.clone();
        b.consumers = a.consumers.clone();
        assert_eq!(a.digest(), b.digest());
        let mut c = a.clone();
        c.credentials.get_mut(&[1; 10]).unwrap().expires_at += 1;
        assert_ne!(a.digest(), c.digest());
        let mut d = a.clone();
        d.tombstones.insert([8; 10], 3_000);
        assert_ne!(a.digest(), d.digest());
        let mut e = a.clone();
        e.keys
            .insert(1, VerifierKey::new(1, vec![8u8; 32]).unwrap());
        assert_ne!(a.digest(), e.digest());
    }

    #[test]
    fn the_shared_vector_gives_the_same_digest() {
        use crate::api_key::tests::unhex;
        let text = include_str!("../../../contracts/config/test-vectors/api-key-v1.json");
        let vector: serde_json::Value = serde_json::from_str(text).unwrap();
        for case in vector["sets"].as_array().unwrap() {
            let name = case["name"].as_str().unwrap();
            let strings = |v: &serde_json::Value| -> Vec<String> {
                v.as_array()
                    .unwrap()
                    .iter()
                    .map(|s| s.as_str().unwrap().to_string())
                    .collect()
            };
            let lookup = |v: &serde_json::Value| -> LookupId {
                unhex(v.as_str().unwrap()).try_into().unwrap()
            };
            let mut data = SetData::default();
            for c in case["consumers"].as_array().unwrap() {
                let id = c["id"].as_str().unwrap();
                data.consumers.insert(
                    Arc::from(id),
                    ConsumerRecord::new(
                        id,
                        c["tenant"].as_str().unwrap(),
                        strings(&c["scopes"]),
                        strings(&c["roles"]),
                    ),
                );
            }
            for k in case["verifier_keys"].as_array().unwrap() {
                let version = k["version"].as_u64().unwrap() as u32;
                data.keys.insert(
                    version,
                    VerifierKey::new(version, unhex(k["key_hex"].as_str().unwrap())).unwrap(),
                );
            }
            for m in case["credentials"].as_array().unwrap() {
                let lookup_id = lookup(&m["lookup_id_hex"]);
                data.credentials.insert(
                    lookup_id,
                    CredentialRecord {
                        lookup_id,
                        vk_version: m["vk_version"].as_u64().unwrap() as u32,
                        mac: unhex(m["mac_hex"].as_str().unwrap()).try_into().unwrap(),
                        consumer: Arc::from(m["consumer"].as_str().unwrap()),
                        expires_at: m["expires_at"].as_i64().unwrap(),
                    },
                );
            }
            for t in case["tombstones"].as_array().unwrap() {
                data.tombstones
                    .insert(lookup(&t["lookup_id_hex"]), t["until"].as_i64().unwrap());
            }
            assert_eq!(
                hex(&data.digest()),
                case["sha256_hex"].as_str().unwrap(),
                "{name}"
            );
        }
    }

    #[test]
    fn scopes_and_roles_are_sorted_and_unique_whatever_the_sender_did() {
        let record = ConsumerRecord::new(
            "acme",
            "default",
            vec!["zeta".into(), "alpha".into(), "zeta".into()],
            vec!["viewer".into(), "admin".into()],
        );
        assert_eq!(&record.scopes[..], ["alpha", "zeta"]);
        assert_eq!(&record.roles[..], ["admin", "viewer"]);
    }

    #[test]
    fn validation_catches_dangling_references_and_overlaps() {
        assert!(sample().validate().is_ok());
        let mut d = sample();
        d.consumers.clear();
        assert!(matches!(d.validate(), Err(Nack::SetInvalid(_))));
        let mut d = sample();
        d.keys.clear();
        assert!(matches!(d.validate(), Err(Nack::SetInvalid(_))));
        let mut d = sample();
        d.tombstones.insert([1; 10], 3_000);
        assert!(matches!(d.validate(), Err(Nack::SetInvalid(_))));
        let mut d = sample();
        d.consumers.get_mut(&Arc::from("acme")).unwrap().scopes =
            Arc::from(vec!["has space".to_string()]);
        assert!(matches!(d.validate(), Err(Nack::SetInvalid(_))));
    }

    #[test]
    fn an_expiry_is_accepted_up_to_the_bound_and_refused_beyond_it() {
        let mut d = sample();
        d.credentials.get_mut(&[1; 10]).unwrap().expires_at = MAX_EXPIRY_UNIX;
        d.tombstones.insert([8; 10], MAX_EXPIRY_UNIX);
        assert!(d.validate().is_ok());
        d.credentials.get_mut(&[1; 10]).unwrap().expires_at = MAX_EXPIRY_UNIX + 1;
        assert!(matches!(d.validate(), Err(Nack::SetInvalid(_))));
        d.credentials.get_mut(&[1; 10]).unwrap().expires_at = 2_000;
        d.tombstones.insert([8; 10], MAX_EXPIRY_UNIX + 1);
        assert!(matches!(d.validate(), Err(Nack::SetInvalid(_))));
        d.tombstones.insert([8; 10], -1);
        assert!(matches!(d.validate(), Err(Nack::SetInvalid(_))));
        d.tombstones.remove(&[8; 10]);
        d.credentials.get_mut(&[1; 10]).unwrap().expires_at = -1;
        assert!(matches!(d.validate(), Err(Nack::SetInvalid(_))));
    }

    #[test]
    fn validation_enforces_the_caps() {
        let mut d = sample();
        for n in 0..MAX_CREDENTIALS as u32 {
            let mut id = [0u8; 10];
            id[..4].copy_from_slice(&n.to_be_bytes());
            id[9] = 0xAA;
            d.tombstones.insert(id, 3_000);
        }
        assert_eq!(d.validate(), Err(Nack::TooLarge));
    }

    #[test]
    fn a_consumer_holds_at_most_ten_active_credentials() {
        let mut d = sample();
        d.consumers.insert(Arc::from("zed"), consumer("zed"));
        // `acme` already holds three; bring it to ten.
        for n in 0x20..0x27u8 {
            d.credentials.insert([n; 10], credential(n, "acme", 2_000));
        }
        assert_eq!(
            d.credentials
                .values()
                .filter(|c| &*c.consumer == "acme")
                .count(),
            MAX_CREDENTIALS_PER_CONSUMER
        );
        assert!(d.validate().is_ok(), "ten are accepted");
        // Another consumer's credentials do not count against `acme`.
        d.credentials
            .insert([0x30; 10], credential(0x30, "zed", 2_000));
        assert!(d.validate().is_ok());
        d.credentials
            .insert([0x31; 10], credential(0x31, "acme", 2_000));
        assert!(
            matches!(d.validate(), Err(Nack::SetInvalid(_))),
            "eleven are refused"
        );
    }

    #[test]
    fn scopes_that_differ_only_by_a_comma_have_different_digests() {
        let with = |scopes: &[&str], roles: &[&str]| {
            let mut d = sample();
            d.consumers.insert(
                Arc::from("acme"),
                ConsumerRecord::new(
                    "acme",
                    "default",
                    scopes.iter().map(|s| s.to_string()).collect(),
                    roles.iter().map(|s| s.to_string()).collect(),
                ),
            );
            d.digest()
        };
        assert_ne!(with(&["a,b"], &[]), with(&["a", "b"], &[]));
        assert_ne!(with(&[], &["a,b"]), with(&[], &["a", "b"]));
        assert_ne!(
            with(&["-"], &[]),
            with(&[], &[]),
            "one scope named like the empty marker"
        );
        assert_ne!(with(&["a"], &["b"]), with(&["b"], &["a"]));
    }

    #[test]
    fn a_delta_produces_the_set_a_full_message_would_carry() {
        let base = sample();
        let mut delta = Delta {
            generation: 2,
            base_generation: 1,
            issued_at: 100,
            upsert_credentials: vec![credential(4, "acme", 2_000)],
            revoked: vec![([1; 10], 2_000)],
            remove_credentials: vec![[2; 10]],
            ..Delta::default()
        };
        let after = delta.apply_to(&base).unwrap();
        assert!(after.credentials.contains_key(&[4; 10]));
        assert!(!after.credentials.contains_key(&[1; 10]));
        assert!(!after.credentials.contains_key(&[2; 10]));
        assert_eq!(after.tombstones.get(&[1; 10]), Some(&2_000));
        assert!(after.validate().is_ok());
        delta.remove_consumers = vec![Arc::from("acme")];
        delta.upsert_consumers = vec![consumer("acme")];
        assert!(delta.apply_to(&base).is_err());
    }

    #[test]
    fn expired_entries_are_pruned_at_the_issue_time() {
        let mut d = sample();
        d.prune(2_000);
        assert!(d.credentials.is_empty(), "expires_at == as_of is expired");
        assert_eq!(d.tombstones.len(), 1);
        d.prune(3_000);
        assert!(d.tombstones.is_empty());
    }

    #[test]
    fn debug_hides_verifier_keys() {
        let shown = format!("{:?}", sample());
        assert!(!shown.contains("[7, 7"));
        assert!(shown.contains("VerifierKey"));
        // Nothing of the key, in any form, is in the printed key.
        let shown = format!(
            "{:?}",
            VerifierKey::new(3, vec![0xC4; VERIFIER_KEY_BYTES]).unwrap()
        );
        assert_eq!(shown, "VerifierKey { version: 3, .. }");
    }

    #[test]
    fn a_verifier_key_is_an_hmac_key_and_compares_by_content() {
        let key = |version, byte| VerifierKey::new(version, vec![byte; 32]).unwrap();
        let a = key(1, 7);
        assert_eq!(a, key(1, 7));
        assert_ne!(a, key(1, 8));
        assert_ne!(a, key(2, 7));
        let id = [1u8; 10];
        let secret = [2u8; 32];
        assert_eq!(
            crate::api_key::mac_with(a.hmac(), &id, &secret),
            crate::api_key::mac(&[7u8; 32], &id, &secret)
        );
        // Only 32 bytes make a key: an empty, short or long one is refused.
        for len in [0, 1, 31, 33, 64] {
            assert!(
                matches!(
                    VerifierKey::new(1, vec![7u8; len]),
                    Err(Nack::SetInvalid(_))
                ),
                "{len} bytes"
            );
        }
    }
}
