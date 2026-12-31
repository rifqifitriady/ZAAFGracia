//! The node side of the credential channel (credentials design §5.2): the
//! conversion of the wire messages to the model of `gateway-policy`, the
//! answers, and the fence file.
//!
//! The sets themselves live in the process registry of `gateway-policy`; this
//! module only translates and persists. No verifier key, MAC or consumer is
//! ever put into an event or an error message.

use std::sync::Arc;
use std::time::Instant;

use gateway_policy::credential_set::{
    CertEntry, ConsumerRecord, CredentialRecord, Delta, Denied, Digest, FullSet, MatchKind, Nack,
    SetData, SetKind, VerifierKey,
};
use gateway_policy::registry::{CredentialRegistry, Fence, KeySetHandle, TOO_MANY_KEY_SETS};
use prost::Message;
use serde_json::json;

use crate::cache::Cache;
use crate::client::{EventLevel, Events};
use crate::proto;

/// The cap of one credential message (credentials design §5.2). The
/// distributor refuses to build more than 1.8 MiB.
pub const MAX_MESSAGE_BYTES: usize = 2 * 1024 * 1024;

/// Fences of a previous run go back into the registry before the first
/// message, so a restart does not forget what was revoked.
pub fn restore_fences(cache: &Cache, registry: &CredentialRegistry) {
    for (id, fence) in cache.load_credentials() {
        // A file this node wrote names few key sets, all slugs; one that does
        // not is not allowed to grow the registry.
        if let Ok(handle) = registry.try_channel(&id) {
            handle.restore(fence);
        }
    }
}

/// `restore_fences` for the registry of this process.
pub fn restore_process_fences(cache: &Cache) {
    restore_fences(cache, gateway_policy::registry::credential_registry());
}

/// `Hello.credential_state`: what is held in memory.
pub fn hello_state(registry: &CredentialRegistry) -> Vec<proto::CredentialState> {
    registry
        .held()
        .into_iter()
        .map(|(key_set_id, epoch, generation)| proto::CredentialState {
            key_set_id,
            epoch,
            generation,
        })
        .collect()
}

fn digest(bytes: &[u8]) -> Result<Digest, Nack> {
    bytes
        .try_into()
        .map_err(|_| Nack::SetInvalid("a digest is not 32 bytes"))
}

fn consumer(c: &proto::CredentialConsumer) -> ConsumerRecord {
    ConsumerRecord::new(&c.id, &c.tenant, c.scopes.clone(), c.roles.clone())
}

fn key(k: &proto::VerifierKey) -> Result<VerifierKey, Nack> {
    if k.vk_version == 0 {
        return Err(Nack::SetInvalid("a verifier key has no version"));
    }
    // `VerifierKey::new` refuses any length but 32 bytes, an empty key
    // included, and clears the copy it is given.
    VerifierKey::new(k.vk_version, k.key.clone())
}

fn lookup_id(bytes: &[u8]) -> Result<[u8; 10], Nack> {
    bytes
        .try_into()
        .map_err(|_| Nack::SetInvalid("a lookup id is not 10 bytes"))
}

fn credential(e: &proto::CredentialEntry, consumer: Arc<str>) -> Result<CredentialRecord, Nack> {
    if e.match_kind != 0 || !e.match_value.is_empty() {
        return Err(Nack::SetInvalid(
            "an API key entry carries a certificate match",
        ));
    }
    Ok(CredentialRecord {
        lookup_id: e
            .lookup_id
            .as_slice()
            .try_into()
            .map_err(|_| Nack::SetInvalid("a lookup id is not 10 bytes"))?,
        vk_version: e.vk_version,
        mac: e
            .mac
            .as_slice()
            .try_into()
            .map_err(|_| Nack::SetInvalid("a verifier is not 32 bytes"))?,
        consumer,
        expires_at: e.expires_at_unix,
    })
}

/// An entry of a client-certificate set. Its verifier fields stay empty.
fn cert_entry(e: &proto::CredentialEntry, consumer: Arc<str>) -> Result<CertEntry, Nack> {
    if e.vk_version != 0 || !e.mac.is_empty() {
        return Err(Nack::SetInvalid(
            "a certificate entry carries an API key verifier",
        ));
    }
    let kind = match proto::CertMatchKind::try_from(e.match_kind) {
        Ok(proto::CertMatchKind::CertMatchSanUri) => MatchKind::SanUri,
        Ok(proto::CertMatchKind::CertMatchSanDns) => MatchKind::SanDns,
        Ok(proto::CertMatchKind::CertMatchSpkiSha256) => MatchKind::SpkiSha256,
        _ => {
            return Err(Nack::SetInvalid(
                "the kind of a certificate match is unknown",
            ));
        }
    };
    CertEntry::new(
        lookup_id(&e.lookup_id)?,
        kind,
        e.match_value.clone(),
        consumer,
        e.expires_at_unix,
    )
}

/// What one `CredentialRevoked` names.
enum Revocation {
    /// An API key or a registered certificate entry, by id.
    Id([u8; 10], i64),
    /// A certificate or key hash nobody registered.
    Hash(Denied, i64),
}

fn revoked(r: &proto::CredentialRevoked) -> Result<Revocation, Nack> {
    if r.revoked_kind == 0 {
        if !r.revoked_value.is_empty() {
            return Err(Nack::SetInvalid("a revoked hash has no kind"));
        }
        return Ok(Revocation::Id(lookup_id(&r.lookup_id)?, r.until_unix));
    }
    if !r.lookup_id.is_empty() {
        return Err(Nack::SetInvalid("a revocation names an id and a hash"));
    }
    let hash = r
        .revoked_value
        .as_slice()
        .try_into()
        .map_err(|_| Nack::SetInvalid("a revoked hash is not 32 bytes"))?;
    let denied = match proto::CertRevokedKind::try_from(r.revoked_kind) {
        Ok(proto::CertRevokedKind::CertRevokedCertSha256) => Denied::cert(hash),
        Ok(proto::CertRevokedKind::CertRevokedSpkiSha256) => Denied::spki(hash),
        _ => return Err(Nack::SetInvalid("the kind of a revoked hash is unknown")),
    };
    Ok(Revocation::Hash(denied, r.until_unix))
}

pub fn full_from_proto(set: &proto::CredentialSet) -> Result<FullSet, Nack> {
    if set.encoded_len() > MAX_MESSAGE_BYTES {
        return Err(Nack::TooLarge);
    }
    let kind = match proto::CredentialKind::try_from(set.kind) {
        Ok(proto::CredentialKind::ApiKey) => SetKind::ApiKey,
        Ok(proto::CredentialKind::ClientCert) => SetKind::ClientCert,
        _ => return Err(Nack::SetInvalid("the kind of the set is not supported")),
    };
    let mut data = SetData {
        kind,
        ..SetData::default()
    };
    let mut order = Vec::with_capacity(set.consumers.len());
    for c in &set.consumers {
        let record = consumer(c);
        order.push(Arc::clone(&record.id));
        if data
            .consumers
            .insert(Arc::clone(&record.id), record)
            .is_some()
        {
            return Err(Nack::SetInvalid("a consumer id is listed twice"));
        }
    }
    for entry in &set.credentials {
        let owner = order
            .get(entry.consumer_index as usize)
            .ok_or(Nack::SetInvalid("a consumer index is out of range"))?;
        match kind {
            SetKind::ApiKey => {
                let record = credential(entry, Arc::clone(owner))?;
                if data.credentials.insert(record.lookup_id, record).is_some() {
                    return Err(Nack::SetInvalid("a lookup id is listed twice"));
                }
            }
            SetKind::ClientCert => {
                let record = cert_entry(entry, Arc::clone(owner))?;
                if data.certs.insert(record.id, record).is_some() {
                    return Err(Nack::SetInvalid("an entry id is listed twice"));
                }
            }
        }
    }
    for r in &set.revoked {
        let listed_twice = match revoked(r)? {
            Revocation::Id(id, until) => data.tombstones.insert(id, until).is_some(),
            Revocation::Hash(hash, until) => {
                if kind != SetKind::ClientCert {
                    return Err(Nack::SetInvalid(
                        "an API key set revokes a certificate hash",
                    ));
                }
                data.denied.insert(hash, until).is_some()
            }
        };
        if listed_twice {
            return Err(Nack::SetInvalid("a revoked id is listed twice"));
        }
    }
    if kind == SetKind::ClientCert && !set.verifier_keys.is_empty() {
        return Err(Nack::SetInvalid(
            "a client certificate set carries verifier keys",
        ));
    }
    for k in &set.verifier_keys {
        let k = key(k)?;
        if data.keys.insert(k.version, k).is_some() {
            return Err(Nack::SetInvalid("a verifier key version is listed twice"));
        }
    }
    Ok(FullSet {
        epoch: set.epoch,
        generation: set.generation,
        issued_at: set.issued_at_unix,
        data,
        content_sha256: digest(&set.content_sha256)?,
    })
}

pub fn delta_from_proto(delta: &proto::CredentialDelta) -> Result<Delta, Nack> {
    if delta.encoded_len() > MAX_MESSAGE_BYTES {
        return Err(Nack::TooLarge);
    }
    // A delta carries no kind: an entry that names a certificate match is
    // a certificate entry, any other an API key credential. The set the
    // delta is applied to decides whether either fits.
    let mut upsert_credentials = Vec::new();
    let mut upsert_certs = Vec::new();
    for entry in &delta.upserted_credentials {
        let owner = Arc::from(entry.consumer_id.as_str());
        if entry.match_kind != 0 {
            upsert_certs.push(cert_entry(entry, owner)?);
        } else {
            upsert_credentials.push(credential(entry, owner)?);
        }
    }
    let mut remove_credentials = Vec::new();
    for id in &delta.removed_lookup_ids {
        remove_credentials.push(lookup_id(id)?);
    }
    let mut ids = Vec::new();
    let mut denied = Vec::new();
    for r in &delta.revoked {
        match revoked(r)? {
            Revocation::Id(id, until) => ids.push((id, until)),
            Revocation::Hash(hash, until) => denied.push((hash, until)),
        }
    }
    Ok(Delta {
        epoch: delta.epoch,
        base_generation: delta.base_generation,
        generation: delta.generation,
        issued_at: delta.issued_at_unix,
        upsert_consumers: delta.upserted_consumers.iter().map(consumer).collect(),
        remove_consumers: delta
            .removed_consumer_ids
            .iter()
            .map(|id| Arc::from(id.as_str()))
            .collect(),
        upsert_credentials,
        remove_credentials,
        revoked: ids,
        upsert_certs,
        denied,
        add_keys: delta
            .added_verifier_keys
            .iter()
            .map(key)
            .collect::<Result<_, _>>()?,
        retire_keys: delta.retired_vk_versions.clone(),
        result_sha256: digest(&delta.result_sha256)?,
    })
}

/// What a lane needs to apply messages: the registry, the file and the sink
/// for events.
pub struct Lane<'a> {
    pub node_id: &'a str,
    pub registry: &'a CredentialRegistry,
    pub cache: Option<&'a Arc<Cache>>,
    pub events: &'a Events,
}

impl Lane<'_> {
    fn persist(&self, id: &str) -> impl FnMut(&Fence) -> bool + '_ {
        let id = id.to_string();
        move |fence: &Fence| match self.cache {
            // With `cache.enabled: false` there is no file: the fence lives
            // in memory for this process only.
            None => true,
            Some(cache) => cache
                .store_credentials(&self.registry.fences_with(&id, fence))
                .is_ok(),
        }
    }

    fn result(
        &self,
        key_set: &str,
        epoch: u64,
        generation: u64,
        outcome: Result<(), Nack>,
    ) -> proto::CredentialApplyResult {
        let (status, errors) = match outcome {
            Ok(()) => (proto::ApplyStatus::Ack, Vec::new()),
            Err(nack) => (
                proto::ApplyStatus::Nack,
                vec![proto::ApplyError {
                    code: nack.code().to_string(),
                    pointer: String::new(),
                    message: nack.detail().to_string(),
                }],
            ),
        };
        proto::CredentialApplyResult {
            node_id: self.node_id.to_string(),
            // Only a slug is echoed: any other id is untrusted text of any
            // length, and a reply over the encode cap would be refused by
            // this node's own transport and end the stream.
            key_set_id: if gateway_config::is_slug(key_set) {
                key_set.to_string()
            } else {
                String::new()
            },
            epoch,
            generation,
            status: status as i32,
            errors,
        }
    }

    fn report(
        &self,
        handle: &KeySetHandle,
        outcome: &Result<gateway_policy::registry::Applied, Nack>,
    ) {
        match outcome {
            Ok(applied) => {
                if !applied.unchanged {
                    (self.events)(
                        EventLevel::Info,
                        "credential_set_applied",
                        json!({
                            "key_set": handle.id(),
                            "epoch": applied.epoch,
                            "generation": applied.generation,
                            "entries": applied.entries,
                        }),
                    );
                }
                if applied.resurrected > 0 {
                    (self.events)(
                        EventLevel::Error,
                        "credential_resurrected",
                        json!({ "key_set": handle.id(), "count": applied.resurrected }),
                    );
                }
            }
            Err(nack) => (self.events)(
                EventLevel::Warn,
                "credential_set_rejected",
                json!({ "key_set": handle.id(), "code": nack.code() }),
            ),
        }
    }

    /// A message refused before a handle was needed: it did not convert, or
    /// its key set id is not a slug or would be one too many. The event
    /// carries the id only when it is a slug, never the text of a message.
    fn refuse(
        &self,
        key_set: &str,
        epoch: u64,
        generation: u64,
        nack: Nack,
    ) -> proto::CredentialApplyResult {
        let fields = if gateway_config::is_slug(key_set) {
            json!({ "key_set": key_set, "code": nack.code() })
        } else {
            json!({ "code": nack.code() })
        };
        (self.events)(EventLevel::Warn, "credential_set_rejected", fields);
        if nack == Nack::SetInvalid(TOO_MANY_KEY_SETS) && self.registry.take_full_report() {
            // Every place is taken by a set in use or one whose tombstones
            // still protect a revoked key. The count is all it says, and it
            // says it once until a new id has found a place again.
            (self.events)(
                EventLevel::Warn,
                "credential_key_sets_full",
                json!({ "count": self.registry.len() }),
            );
        }
        self.result(key_set, epoch, generation, Err(nack))
    }

    pub fn on_set(&self, set: &proto::CredentialSet, now: Instant) -> proto::CredentialApplyResult {
        // The message is converted before a handle is taken, so one that does
        // not convert never uses one of the key set slots.
        let full = match full_from_proto(set) {
            Ok(full) => full,
            Err(nack) => return self.refuse(&set.key_set_id, set.epoch, set.generation, nack),
        };
        let handle = match self.registry.try_channel(&set.key_set_id) {
            Ok(handle) => handle,
            Err(nack) => return self.refuse(&set.key_set_id, set.epoch, set.generation, nack),
        };
        let outcome = handle.apply_full(full, &mut self.persist(&set.key_set_id), now);
        self.report(&handle, &outcome);
        self.result(
            &set.key_set_id,
            set.epoch,
            set.generation,
            outcome.map(|_| ()),
        )
    }

    pub fn on_delta(
        &self,
        delta: &proto::CredentialDelta,
        now: Instant,
    ) -> proto::CredentialApplyResult {
        let converted = match delta_from_proto(delta) {
            Ok(converted) => converted,
            Err(nack) => {
                return self.refuse(&delta.key_set_id, delta.epoch, delta.generation, nack);
            }
        };
        let handle = match self.registry.try_channel(&delta.key_set_id) {
            Ok(handle) => handle,
            Err(nack) => {
                return self.refuse(&delta.key_set_id, delta.epoch, delta.generation, nack);
            }
        };
        let outcome = handle.apply_delta(converted, &mut self.persist(&delta.key_set_id), now);
        self.report(&handle, &outcome);
        self.result(
            &delta.key_set_id,
            delta.epoch,
            delta.generation,
            outcome.map(|_| ()),
        )
    }

    /// A beacon renews freshness when it matches what is held. One that does
    /// not match is ignored: the distributor resynchronises through the
    /// next set or delta.
    pub fn on_status(&self, status: &proto::CredentialSetStatus, now: Instant) -> bool {
        // A beacon never creates a handle: it can only renew a set held.
        let held = self
            .registry
            .held()
            .into_iter()
            .any(|(id, epoch, generation)| {
                id == status.key_set_id && epoch == status.epoch && generation == status.generation
            });
        held && self.registry.channel(&status.key_set_id).beacon(
            status.epoch,
            status.generation,
            now,
        )
    }
}

/// The key sets a configuration declares (`spec.credential_sets`) of which
/// `registry` holds no copy yet. A payload that does not parse, or declares
/// none, gives an empty list: the configuration's own checks refuse the
/// first, and the second has nothing to wait for.
///
/// The node answers a configuration that declares a missing set with the
/// temporary `CREDENTIALS_PENDING`, so a revision never goes live on a node
/// where every route that binds a key could only answer 503. Only the stream
/// asks: a configuration restored from the cache at start-up is applied
/// whatever the sets, because the node must come up and serve what it can
/// while the control plane is away. The answer carries ids only.
pub fn pending_sets(payload: &[u8], registry: &CredentialRegistry) -> Vec<String> {
    let Ok(document) = serde_json::from_slice::<serde_json::Value>(payload) else {
        return Vec::new();
    };
    let held: std::collections::HashSet<String> =
        registry.held().into_iter().map(|(id, _, _)| id).collect();
    document
        .pointer("/spec/credential_sets")
        .and_then(|sets| sets.as_array())
        .into_iter()
        .flatten()
        .filter_map(|set| set.get("id")?.as_str())
        .filter(|id| !held.contains(*id))
        .map(str::to_string)
        .collect()
}

/// `pending_sets` against the registry of this process.
pub fn pending_process_sets(payload: &[u8]) -> Vec<String> {
    pending_sets(payload, gateway_policy::registry::credential_registry())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clock::{Clock, TestClock};
    use gateway_policy::api_key::mac;
    use gateway_policy::registry::{Availability, Posture};
    use std::os::unix::fs::DirBuilderExt;
    use std::sync::Mutex;

    use std::collections::BTreeMap;

    /// The fence of every key set that has one, as a copy. It reads the handles
    /// one by one and never persists. Unlike the file, it does not drop
    /// tombstones that expired.
    pub fn fence_map(registry: &CredentialRegistry) -> BTreeMap<String, Fence> {
        registry
            .statuses(Instant::now())
            .into_iter()
            .map(|status| {
                let fence = registry.channel(&status.key_set).fence();
                (status.key_set, fence)
            })
            .filter(|(_, fence)| fence.generation > 0 || !fence.tombstones.is_empty())
            .collect()
    }

    const VERIFIER: [u8; 32] = [7; 32];

    fn sink() -> (Events, Arc<Mutex<Vec<String>>>) {
        let seen = Arc::new(Mutex::new(Vec::new()));
        let s = Arc::clone(&seen);
        (
            Arc::new(move |_, name, fields| s.lock().unwrap().push(format!("{name} {fields}"))),
            seen,
        )
    }

    fn consumer_msg(id: &str) -> proto::CredentialConsumer {
        proto::CredentialConsumer {
            id: id.into(),
            tenant: "default".into(),
            scopes: vec!["orders:read".into()],
            roles: vec![],
        }
    }

    fn entry(n: u8, expires: i64) -> proto::CredentialEntry {
        proto::CredentialEntry {
            lookup_id: vec![n; 10],
            vk_version: 1,
            mac: mac(&VERIFIER, &[n; 10], &[5; 32]).to_vec(),
            consumer_index: 0,
            expires_at_unix: expires,
            consumer_id: String::new(),
            ..Default::default()
        }
    }

    #[test]
    fn a_declared_set_that_has_not_arrived_is_pending() {
        let registry = CredentialRegistry::new();
        let (events, _) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        let payload = br#"{"spec": {"credential_sets": [
            {"id": "partners", "kind": "api_key"}, {"id": "later", "kind": "api_key"}]}}"#;
        assert_eq!(pending_sets(payload, &registry), ["partners", "later"]);
        let result = lane.on_set(&full_set(1), Instant::now());
        assert_eq!(result.status, proto::ApplyStatus::Ack as i32, "{result:?}");
        assert_eq!(pending_sets(payload, &registry), ["later"]);
        // Nothing declared, or not a document: nothing to wait for.
        assert!(pending_sets(br#"{"spec": {}}"#, &registry).is_empty());
        assert!(pending_sets(b"not json", &registry).is_empty());
    }

    fn full_set(generation: u64) -> proto::CredentialSet {
        let mut set = proto::CredentialSet {
            key_set_id: "partners".into(),
            kind: proto::CredentialKind::ApiKey as i32,
            epoch: 1,
            generation,
            issued_at_unix: 1_000,
            consumers: vec![consumer_msg("acme")],
            credentials: vec![entry(1, 5_000), entry(2, 5_000)],
            revoked: vec![proto::CredentialRevoked {
                lookup_id: vec![9; 10],
                until_unix: 6_000,
                ..Default::default()
            }],
            verifier_keys: vec![proto::VerifierKey {
                vk_version: 1,
                key: VERIFIER.to_vec(),
            }],
            content_sha256: vec![0; 32],
        };
        set.content_sha256 = full_from_proto(&set).unwrap().data.digest().to_vec();
        set
    }

    #[test]
    fn a_full_set_is_applied_acknowledged_and_reported_in_the_hello() {
        let registry = CredentialRegistry::new();
        let (events, seen) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        let result = lane.on_set(&full_set(3), Instant::now());
        assert_eq!(result.status, proto::ApplyStatus::Ack as i32, "{result:?}");
        assert_eq!((result.epoch, result.generation), (1, 3));
        let state = hello_state(&registry);
        assert_eq!(state.len(), 1);
        assert_eq!((state[0].epoch, state[0].generation), (1, 3));
        assert!(
            seen.lock()
                .unwrap()
                .iter()
                .any(|l| l.starts_with("credential_set_applied"))
        );
        let handle = registry.channel("partners");
        assert_eq!(
            handle.availability(&Posture::default(), Instant::now()),
            Availability::Fresh
        );
    }

    #[test]
    fn bad_messages_are_nacked_with_a_code_and_no_value() {
        let registry = CredentialRegistry::new();
        let (events, seen) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        let mut bad_digest = full_set(1);
        bad_digest.content_sha256[0] ^= 1;
        let nack = lane.on_set(&bad_digest, Instant::now());
        assert_eq!(nack.status, proto::ApplyStatus::Nack as i32);
        assert_eq!(nack.errors[0].code, "CREDENTIAL_SET_INVALID");
        // A kind this node does not know, or none.
        for kind in [0, 9] {
            let mut other = full_set(1);
            other.kind = kind;
            assert_eq!(
                lane.on_set(&other, Instant::now()).errors[0].code,
                "CREDENTIAL_SET_INVALID",
                "kind {kind}"
            );
        }
        // API key entries in a certificate set.
        let mut cert = full_set(1);
        cert.kind = proto::CredentialKind::ClientCert as i32;
        assert_eq!(
            lane.on_set(&cert, Instant::now()).errors[0].code,
            "CREDENTIAL_SET_INVALID"
        );
        let mut index = full_set(1);
        index.credentials[0].consumer_index = 4;
        assert_eq!(
            lane.on_set(&index, Instant::now()).errors[0].code,
            "CREDENTIAL_SET_INVALID"
        );
        let delta = proto::CredentialDelta {
            key_set_id: "partners".into(),
            epoch: 1,
            base_generation: 1,
            generation: 2,
            result_sha256: vec![0; 32],
            ..Default::default()
        };
        assert_eq!(
            lane.on_delta(&delta, Instant::now()).errors[0].code,
            "CREDENTIAL_BASE_MISMATCH"
        );
        let text = seen.lock().unwrap().join("\n");
        assert!(text.contains("credential_set_rejected"));
        assert!(!text.contains("0707"), "{text}");
    }

    const SPKI: [u8; 32] = [0xab; 32];

    fn cert_msg(n: u8, kind: proto::CertMatchKind, value: &[u8]) -> proto::CredentialEntry {
        proto::CredentialEntry {
            lookup_id: vec![n; 10],
            consumer_index: 0,
            expires_at_unix: 5_000,
            match_kind: kind as i32,
            match_value: value.to_vec(),
            ..Default::default()
        }
    }

    fn cert_set(generation: u64) -> proto::CredentialSet {
        let mut set = proto::CredentialSet {
            key_set_id: "certs".into(),
            kind: proto::CredentialKind::ClientCert as i32,
            epoch: 1,
            generation,
            issued_at_unix: 1_000,
            consumers: vec![consumer_msg("acme")],
            credentials: vec![
                cert_msg(
                    1,
                    proto::CertMatchKind::CertMatchSanUri,
                    b"spiffe://example.test/ns/a/sa/b",
                ),
                cert_msg(
                    2,
                    proto::CertMatchKind::CertMatchSanDns,
                    b"client.example.test",
                ),
                cert_msg(3, proto::CertMatchKind::CertMatchSpkiSha256, &SPKI),
            ],
            revoked: vec![
                proto::CredentialRevoked {
                    lookup_id: vec![9; 10],
                    until_unix: 6_000,
                    ..Default::default()
                },
                proto::CredentialRevoked {
                    revoked_kind: proto::CertRevokedKind::CertRevokedCertSha256 as i32,
                    revoked_value: vec![4; 32],
                    until_unix: 6_000,
                    ..Default::default()
                },
                proto::CredentialRevoked {
                    revoked_kind: proto::CertRevokedKind::CertRevokedSpkiSha256 as i32,
                    revoked_value: vec![5; 32],
                    until_unix: 7_000,
                    ..Default::default()
                },
            ],
            verifier_keys: vec![],
            content_sha256: vec![0; 32],
        };
        set.content_sha256 = full_from_proto(&set).unwrap().data.digest().to_vec();
        set
    }

    #[test]
    fn a_client_cert_set_is_converted() {
        let full = full_from_proto(&cert_set(2)).unwrap();
        assert_eq!(full.data.kind, SetKind::ClientCert);
        assert_eq!(full.data.certs.len(), 3);
        assert!(full.data.credentials.is_empty() && full.data.keys.is_empty());
        let spki = &full.data.certs[&[3; 10]];
        assert_eq!(spki.kind, MatchKind::SpkiSha256);
        assert_eq!(&*spki.value, &SPKI[..]);
        assert_eq!(&*spki.consumer, "acme");
        assert_eq!(full.data.tombstones.len(), 1);
        assert_eq!(full.data.denied.len(), 2);
        assert_eq!(full.data.denied[&Denied::cert([4; 32])], 6_000);
        assert_eq!(full.data.denied[&Denied::spki([5; 32])], 7_000);
        // The same set applied is acknowledged and held as a certificate set.
        let registry = CredentialRegistry::new();
        let (events, _) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        let result = lane.on_set(&cert_set(2), Instant::now());
        assert_eq!(result.status, proto::ApplyStatus::Ack as i32, "{result:?}");
        assert_eq!(registry.channel("certs").kind(), Some(SetKind::ClientCert));
    }

    #[test]
    fn a_client_cert_set_is_no_longer_reserved() {
        let registry = CredentialRegistry::new();
        let (events, _) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        let result = lane.on_set(&cert_set(1), Instant::now());
        assert_eq!(result.status, proto::ApplyStatus::Ack as i32, "{result:?}");
        assert!(result.errors.is_empty());
    }

    fn invalid(set: &proto::CredentialSet) -> bool {
        matches!(full_from_proto(set), Err(Nack::SetInvalid(_)))
    }

    #[test]
    fn an_unknown_match_kind_is_credential_set_invalid() {
        for kind in [0, 4, 99] {
            let mut set = cert_set(1);
            set.credentials[0].match_kind = kind;
            assert!(invalid(&set), "kind {kind}");
        }
        let mut revoked = cert_set(1);
        revoked.revoked[1].revoked_kind = 7;
        assert!(invalid(&revoked));
    }

    #[test]
    fn a_wildcard_dns_value_is_credential_set_invalid() {
        for value in [
            "*.example.test",
            "Client.Example.Test",
            "",
            "a b.example.test",
        ] {
            let mut set = cert_set(1);
            set.credentials[1].match_value = value.as_bytes().to_vec();
            assert!(invalid(&set), "{value:?}");
        }
        let mut uri = cert_set(1);
        uri.credentials[0].match_value = b"not a uri".to_vec();
        assert!(invalid(&uri));
    }

    #[test]
    fn a_hash_of_the_wrong_length_is_credential_set_invalid() {
        let mut key = cert_set(1);
        key.credentials[2].match_value = vec![1; 31];
        assert!(invalid(&key));
        let mut revoked = cert_set(1);
        revoked.revoked[1].revoked_value = vec![1; 33];
        assert!(invalid(&revoked));
    }

    #[test]
    fn mixed_up_entries_are_credential_set_invalid() {
        // A verifier on a certificate entry, a certificate match on an API
        // key entry, and a hash revocation that also names an id.
        let mut verifier = cert_set(1);
        verifier.credentials[0].vk_version = 1;
        assert!(invalid(&verifier));
        let mut keyed = full_set(1);
        keyed.credentials[0].match_kind = proto::CertMatchKind::CertMatchSanDns as i32;
        keyed.credentials[0].match_value = b"client.example.test".to_vec();
        assert!(invalid(&keyed));
        let mut both = cert_set(1);
        both.revoked[1].lookup_id = vec![1; 10];
        assert!(invalid(&both));
        // A hash revoked in an API key set; keys in a certificate set.
        let mut api = full_set(1);
        api.revoked[0].revoked_kind = proto::CertRevokedKind::CertRevokedCertSha256 as i32;
        api.revoked[0].revoked_value = vec![1; 32];
        api.revoked[0].lookup_id = vec![];
        assert!(invalid(&api));
        let mut with_keys = cert_set(1);
        with_keys.verifier_keys.push(proto::VerifierKey {
            vk_version: 1,
            key: VERIFIER.to_vec(),
        });
        assert!(invalid(&with_keys));
        // Two entries with one id.
        let mut twice = cert_set(1);
        twice.credentials[1].lookup_id = twice.credentials[0].lookup_id.clone();
        assert!(invalid(&twice));
    }

    #[test]
    fn a_delta_of_certificate_entries_and_hashes_is_converted_by_its_match_kind() {
        let delta = proto::CredentialDelta {
            key_set_id: "certs".into(),
            epoch: 1,
            base_generation: 1,
            generation: 2,
            upserted_credentials: vec![proto::CredentialEntry {
                consumer_id: "acme".into(),
                ..cert_msg(6, proto::CertMatchKind::CertMatchSpkiSha256, &SPKI)
            }],
            removed_lookup_ids: vec![vec![1; 10]],
            revoked: vec![proto::CredentialRevoked {
                revoked_kind: proto::CertRevokedKind::CertRevokedCertSha256 as i32,
                revoked_value: vec![8; 32],
                until_unix: 9_000,
                ..Default::default()
            }],
            result_sha256: vec![0; 32],
            ..Default::default()
        };
        let converted = delta_from_proto(&delta).unwrap();
        assert!(converted.upsert_credentials.is_empty());
        assert_eq!(converted.upsert_certs.len(), 1);
        assert_eq!(&*converted.upsert_certs[0].consumer, "acme");
        assert_eq!(converted.remove_credentials, vec![[1; 10]]);
        assert_eq!(converted.denied, vec![(Denied::cert([8; 32]), 9_000)]);
        assert!(converted.revoked.is_empty());
    }

    #[test]
    fn a_message_for_an_id_that_is_not_a_slug_is_refused_and_not_logged() {
        let registry = CredentialRegistry::new();
        let (events, seen) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        let mut odd = full_set(1);
        odd.key_set_id = "Not A Slug \u{1b}[31m".into();
        let answer = lane.on_set(&odd, Instant::now());
        assert_eq!(answer.errors[0].code, "CREDENTIAL_SET_INVALID");
        assert!(registry.held().is_empty());
        let text = seen.lock().unwrap().join("\n");
        assert!(text.contains("credential_set_rejected"), "{text}");
        assert!(!text.contains("Slug"), "{text}");
    }

    #[test]
    fn a_delta_applies_on_its_base_and_the_beacon_renews() {
        let registry = CredentialRegistry::new();
        let (events, _) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        let now = Instant::now();
        assert_eq!(
            lane.on_set(&full_set(3), now).status,
            proto::ApplyStatus::Ack as i32
        );
        // The delta adds credential 3; its digest comes from the set it makes.
        let mut next = full_set(4);
        next.credentials.push(entry(3, 5_000));
        next.content_sha256 = full_from_proto(&next).unwrap().data.digest().to_vec();
        let delta = proto::CredentialDelta {
            key_set_id: "partners".into(),
            epoch: 1,
            base_generation: 3,
            generation: 4,
            issued_at_unix: 1_000,
            upserted_credentials: vec![proto::CredentialEntry {
                consumer_id: "acme".into(),
                consumer_index: 0,
                ..entry(3, 5_000)
            }],
            result_sha256: next.content_sha256.clone(),
            ..Default::default()
        };
        let result = lane.on_delta(&delta, now);
        assert_eq!(result.status, proto::ApplyStatus::Ack as i32, "{result:?}");
        assert_eq!(registry.statuses(now)[0].entries, 3);
        let beacon = proto::CredentialSetStatus {
            key_set_id: "partners".into(),
            epoch: 1,
            generation: 4,
        };
        assert!(lane.on_status(&beacon, now));
        let stale = proto::CredentialSetStatus {
            generation: 9,
            ..beacon
        };
        assert!(!lane.on_status(&stale, now));
    }

    #[test]
    fn a_message_over_the_cap_is_refused() {
        let mut set = full_set(1);
        set.credentials = (0..40_000u32)
            .map(|i| {
                let mut e = entry(1, 5_000);
                e.lookup_id = [i.to_be_bytes().as_slice(), &[0; 6]].concat();
                e.mac = vec![0xAB; 32];
                e
            })
            .collect();
        assert_eq!(full_from_proto(&set).unwrap_err(), Nack::TooLarge);
    }

    #[test]
    fn a_verifier_key_of_the_wrong_length_is_nacked_not_a_panic() {
        let registry = CredentialRegistry::new();
        let (events, _) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        for bad in [Vec::new(), vec![7; 31], vec![7; 33]] {
            let mut set = full_set(1);
            set.verifier_keys[0].key = bad;
            let answer = lane.on_set(&set, Instant::now());
            assert_eq!(answer.errors[0].code, "CREDENTIAL_SET_INVALID");
            assert_eq!(answer.errors[0].message, "a verifier key is not 32 bytes");
        }
        let mut no_version = full_set(1);
        no_version.verifier_keys[0].vk_version = 0;
        assert_eq!(
            lane.on_set(&no_version, Instant::now()).errors[0].code,
            "CREDENTIAL_SET_INVALID"
        );
        let delta = proto::CredentialDelta {
            key_set_id: "partners".into(),
            epoch: 1,
            base_generation: 1,
            generation: 2,
            added_verifier_keys: vec![proto::VerifierKey {
                vk_version: 2,
                key: Vec::new(),
            }],
            result_sha256: vec![0; 32],
            ..Default::default()
        };
        assert_eq!(
            delta_from_proto(&delta).unwrap_err(),
            Nack::SetInvalid("a verifier key is not 32 bytes")
        );
        assert!(hello_state(&registry).is_empty());
    }

    #[test]
    fn a_beacon_renews_only_a_set_held_and_creates_no_handle() {
        let registry = CredentialRegistry::new();
        let (events, _) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        let beacon = proto::CredentialSetStatus {
            key_set_id: "stranger".into(),
            epoch: 1,
            generation: 1,
        };
        assert!(!lane.on_status(&beacon, Instant::now()));
        assert!(registry.statuses(Instant::now()).is_empty());
    }

    #[test]
    fn the_fence_is_written_before_the_ack_and_restored_without_claiming_the_set() {
        let dir = std::env::temp_dir().join(format!("zaaf-lane-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::DirBuilder::new().mode(0o700).create(&dir).unwrap();
        let (quiet, _) = sink();
        let cache = Arc::new(
            Cache::open(
                &dir,
                "edge-1",
                "0.2.0",
                vec!["credential_sets".into()],
                TestClock::new(1_000) as Arc<dyn Clock>,
                quiet,
            )
            .unwrap(),
        );
        let (events, _) = sink();
        let first = CredentialRegistry::new();
        let lane = Lane {
            node_id: "edge-1",
            registry: &first,
            cache: Some(&cache),
            events: &events,
        };
        assert_eq!(
            lane.on_set(&full_set(3), Instant::now()).status,
            proto::ApplyStatus::Ack as i32
        );
        let written = fence_map(&first);
        assert_eq!(written["partners"].generation, 3);
        assert!(written["partners"].tombstones.contains_key(&[9; 10]));
        assert_eq!(cache.load_credentials(), written);

        // A restart: the fence comes back, but the Hello does not claim a set.
        let second = CredentialRegistry::new();
        restore_fences(&cache, &second);
        assert_eq!(fence_map(&second), written);
        assert!(hello_state(&second).is_empty());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn an_oversized_key_set_id_is_not_echoed_and_the_reply_fits_the_transport() {
        let registry = CredentialRegistry::new();
        let (events, seen) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        let mut set = full_set(1);
        set.key_set_id = "x".repeat(300 * 1024);
        let answer = lane.on_set(&set, Instant::now());
        assert_eq!(answer.errors[0].code, "CREDENTIAL_SET_INVALID");
        assert!(answer.key_set_id.is_empty());
        assert!(
            answer.encoded_len() + 1024 < crate::client::ENCODE_CAP,
            "{}",
            answer.encoded_len()
        );
        let delta = proto::CredentialDelta {
            key_set_id: "y".repeat(300 * 1024),
            result_sha256: vec![0; 32],
            ..Default::default()
        };
        let answer = lane.on_delta(&delta, Instant::now());
        assert!(answer.key_set_id.is_empty());
        assert!(answer.encoded_len() + 1024 < crate::client::ENCODE_CAP);
        let text = seen.lock().unwrap().join("\n");
        assert!(!text.contains("xxxx") && !text.contains("yyyy"));
        assert!(registry.statuses(Instant::now()).is_empty());
    }

    #[test]
    fn messages_that_do_not_convert_take_no_key_set_slot() {
        let registry = CredentialRegistry::new();
        let (events, _) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        for n in 0..33 {
            let mut set = full_set(1);
            set.key_set_id = format!("set-{n}");
            set.content_sha256.truncate(5);
            let answer = lane.on_set(&set, Instant::now());
            assert_eq!(answer.errors[0].code, "CREDENTIAL_SET_INVALID");
            assert_eq!(answer.key_set_id, format!("set-{n}"));
            let delta = proto::CredentialDelta {
                key_set_id: format!("delta-{n}"),
                result_sha256: vec![0; 5],
                ..Default::default()
            };
            assert_eq!(
                lane.on_delta(&delta, Instant::now()).errors[0].code,
                "CREDENTIAL_SET_INVALID"
            );
        }
        assert!(registry.statuses(Instant::now()).is_empty());
        // The slots are all still free for a valid set.
        let answer = lane.on_set(&full_set(1), Instant::now());
        assert_eq!(answer.status, proto::ApplyStatus::Ack as i32);
        assert_eq!(registry.statuses(Instant::now()).len(), 1);
    }

    /// A message that converts but is refused (a bad digest, a delta with
    /// no base) leaves a handle with nothing in it. Such handles make room
    /// for a valid set instead of filling the registry for good.
    #[test]
    fn refused_messages_do_not_keep_a_key_set_slot() {
        use gateway_policy::registry::MAX_KEY_SETS;
        let registry = CredentialRegistry::new();
        let (events, seen) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        for n in 0..MAX_KEY_SETS {
            let answer = if n % 2 == 0 {
                let mut set = full_set(1);
                set.key_set_id = format!("set-{n}");
                set.content_sha256[0] ^= 1;
                lane.on_set(&set, Instant::now())
            } else {
                let delta = proto::CredentialDelta {
                    key_set_id: format!("set-{n}"),
                    epoch: 1,
                    base_generation: 1,
                    generation: 2,
                    result_sha256: vec![0; 32],
                    ..Default::default()
                };
                lane.on_delta(&delta, Instant::now())
            };
            assert_eq!(answer.status, proto::ApplyStatus::Nack as i32);
        }
        assert_eq!(registry.len(), MAX_KEY_SETS);
        let answer = lane.on_set(&full_set(1), Instant::now());
        assert_eq!(answer.status, proto::ApplyStatus::Ack as i32, "{answer:?}");
        assert_eq!(registry.held().len(), 1);
        assert!(
            !seen
                .lock()
                .unwrap()
                .iter()
                .any(|l| l.starts_with("credential_key_sets_full"))
        );
    }

    /// A node that was sent a full registry of sets and restarts gets them
    /// back from the file with nothing in memory and every tombstone
    /// expired: a new set takes a place, and the next file names only it.
    #[test]
    fn a_full_fence_file_makes_room_after_a_restart() {
        use gateway_policy::registry::MAX_KEY_SETS;
        let dir = std::env::temp_dir().join(format!("zaaf-lane-full-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::DirBuilder::new().mode(0o700).create(&dir).unwrap();
        let (quiet, _) = sink();
        let cache = Arc::new(
            Cache::open(
                &dir,
                "edge-1",
                "0.2.0",
                vec!["credential_sets".into()],
                TestClock::new(1_000) as Arc<dyn Clock>,
                quiet,
            )
            .unwrap(),
        );
        let (events, _) = sink();
        let first = CredentialRegistry::new();
        let lane = Lane {
            node_id: "edge-1",
            registry: &first,
            cache: Some(&cache),
            events: &events,
        };
        for n in 0..MAX_KEY_SETS {
            let mut set = full_set(2);
            set.key_set_id = format!("old-{n:02}");
            assert_eq!(
                lane.on_set(&set, Instant::now()).status,
                proto::ApplyStatus::Ack as i32
            );
        }
        // Every set is held, so every fence is in the file.
        assert_eq!(cache.load_credentials().len(), MAX_KEY_SETS);

        let second = CredentialRegistry::new();
        restore_fences(&cache, &second);
        assert_eq!(second.len(), MAX_KEY_SETS);
        let lane = Lane {
            node_id: "edge-1",
            registry: &second,
            cache: Some(&cache),
            events: &events,
        };
        let answer = lane.on_set(&full_set(1), Instant::now());
        assert_eq!(answer.status, proto::ApplyStatus::Ack as i32, "{answer:?}");
        let file = cache.load_credentials();
        assert_eq!(file.keys().collect::<Vec<_>>(), ["partners"]);

        let third = CredentialRegistry::new();
        restore_fences(&cache, &third);
        assert_eq!(third.len(), 1);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// With every place taken by a set whose tombstones still protect a
    /// revoked key, a new id is refused and the node says so, with a count
    /// and no id.
    #[test]
    fn a_registry_with_no_idle_place_refuses_and_warns() {
        use gateway_policy::registry::MAX_KEY_SETS;
        let registry = CredentialRegistry::new();
        let (events, seen) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        let far = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs() as i64
            + 3_600;
        for n in 0..MAX_KEY_SETS {
            registry
                .try_channel(&format!("kept-{n}"))
                .unwrap()
                .restore(Fence {
                    epoch: 1,
                    generation: 1,
                    tombstones: BTreeMap::from([([3; 10], far)]),
                    ..Fence::default()
                });
        }
        let answer = lane.on_set(&full_set(1), Instant::now());
        assert_eq!(answer.errors[0].code, "CREDENTIAL_SET_INVALID");
        assert_eq!(answer.errors[0].message, TOO_MANY_KEY_SETS);
        let text = seen.lock().unwrap().join("\n");
        assert!(
            text.contains(&format!(
                r#"credential_key_sets_full {{"count":{MAX_KEY_SETS}}}"#
            )),
            "{text}"
        );
    }

    /// A stream that reconnects and sends the same refused set again does not
    /// repeat the warning; the warning comes back once a new id has found a
    /// place and the registry fills up again.
    #[test]
    fn the_full_registry_warning_is_written_once_per_occurrence() {
        use gateway_policy::registry::MAX_KEY_SETS;
        let registry = CredentialRegistry::new();
        let (events, seen) = sink();
        let lane = Lane {
            node_id: "edge-1",
            registry: &registry,
            cache: None,
            events: &events,
        };
        let far = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs() as i64
            + 3_600;
        for n in 0..MAX_KEY_SETS {
            registry
                .try_channel(&format!("kept-{n}"))
                .unwrap()
                .restore(Fence {
                    epoch: 1,
                    generation: 1,
                    tombstones: BTreeMap::from([([3; 10], far)]),
                    ..Fence::default()
                });
        }
        let warnings = || {
            seen.lock()
                .unwrap()
                .iter()
                .filter(|l| l.starts_with("credential_key_sets_full"))
                .count()
        };
        let rejected = || {
            seen.lock()
                .unwrap()
                .iter()
                .filter(|l| l.starts_with("credential_set_rejected"))
                .count()
        };
        for _ in 0..3 {
            let answer = lane.on_set(&full_set(1), Instant::now());
            assert_eq!(answer.errors[0].message, TOO_MANY_KEY_SETS);
        }
        assert_eq!(warnings(), 1);
        assert_eq!(rejected(), 3, "every refusal is still reported");
        // One place becomes idle: the set takes it and the registry is full again.
        registry
            .try_channel("kept-0")
            .unwrap()
            .restore(Fence::default());
        let answer = lane.on_set(&full_set(1), Instant::now());
        assert_eq!(answer.status, proto::ApplyStatus::Ack as i32, "{answer:?}");
        assert_eq!(warnings(), 1);
        let mut other = full_set(1);
        other.key_set_id = "other".into();
        for _ in 0..2 {
            let answer = lane.on_set(&other, Instant::now());
            assert_eq!(answer.errors[0].message, TOO_MANY_KEY_SETS);
        }
        assert_eq!(warnings(), 2, "a new occurrence warns again, once");
        // A message for an id that already holds a place is not a new id
        // finding a place, even when it is refused: it re-arms nothing.
        let mut bad = full_set(2);
        bad.content_sha256[0] ^= 1;
        let answer = lane.on_set(&bad, Instant::now());
        assert_eq!(answer.status, proto::ApplyStatus::Nack as i32);
        let answer = lane.on_set(&other, Instant::now());
        assert_eq!(answer.errors[0].message, TOO_MANY_KEY_SETS);
        assert_eq!(warnings(), 2, "a refused retry does not re-arm the warning");
    }
}
