//! The key sets of client certificates in the registry: what a certificate
//! resolves to, what is refused whatever an entry says, and the fence that
//! keeps a revocation across a restart.

use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::Instant;

use gateway_policy::credential_set::{
    CertEntry, ConsumerRecord, Delta, Denied, FullSet, MatchKind, Nack, SetData, SetKind,
};
use gateway_policy::registry::{
    CertCheck, CertResolution, CredentialRegistry, Fence, KeySetHandle,
};

const NOW: i64 = 1_000;
const SPKI: [u8; 32] = [7; 32];
const CERT: [u8; 32] = [9; 32];

fn entry(n: u8, kind: MatchKind, value: &[u8], consumer: &str, expires_at: i64) -> CertEntry {
    CertEntry::new(
        [n; 10],
        kind,
        value.to_vec(),
        Arc::from(consumer),
        expires_at,
    )
    .expect("a valid entry")
}

fn consumer(id: &str) -> (Arc<str>, ConsumerRecord) {
    (
        Arc::from(id),
        ConsumerRecord::new(id, "acme", vec!["orders:read".into()], vec![]),
    )
}

/// `orders` by URI, `billing` by DNS name and by key hash.
fn data() -> SetData {
    let mut data = SetData::client_cert();
    data.consumers
        .extend([consumer("orders"), consumer("billing")]);
    for e in [
        entry(
            1,
            MatchKind::SanUri,
            b"spiffe://acme/orders",
            "orders",
            5_000,
        ),
        entry(2, MatchKind::SanDns, b"billing.acme.test", "billing", 5_000),
        entry(3, MatchKind::SpkiSha256, &SPKI, "billing", 5_000),
    ] {
        data.certs.insert(e.id, e);
    }
    data
}

fn full(generation: u64, data: SetData) -> FullSet {
    full_in(1, generation, data)
}

fn full_in(epoch: u64, generation: u64, data: SetData) -> FullSet {
    let mut pruned = data.clone();
    pruned.prune(NOW);
    FullSet {
        epoch,
        generation,
        issued_at: NOW,
        content_sha256: pruned.digest(),
        data,
    }
}

fn ok(_: &Fence) -> bool {
    true
}

fn loaded(set: SetData) -> KeyHolder {
    let holder = KeyHolder::new();
    holder
        .0
        .apply_full(full(1, set), &mut ok, Instant::now())
        .unwrap();
    holder
}

fn resolve(
    handle: &KeySetHandle,
    spki: [u8; 32],
    uris: &[&str],
    dns: &[&str],
    now: i64,
) -> CertResolution {
    let uris: Vec<String> = uris.iter().map(|s| s.to_string()).collect();
    let dns: Vec<String> = dns.iter().map(|s| s.to_string()).collect();
    handle.resolve_cert(&spki, &uris, &dns, now)
}

fn matched(resolution: CertResolution) -> (String, String, MatchKind) {
    match resolution {
        CertResolution::Matched(m) => (
            m.consumer.id.to_string(),
            m.consumer.qualified.to_string(),
            m.strongest,
        ),
        other => panic!("expected a match, got {other:?}"),
    }
}

#[test]
fn a_client_cert_set_resolves_each_match_kind() {
    let h = loaded(data());
    assert_eq!(h.kind(), Some(SetKind::ClientCert));
    let (id, qualified, kind) = matched(resolve(&h, [0; 32], &["spiffe://acme/orders"], &[], NOW));
    assert_eq!(
        (id.as_str(), qualified.as_str()),
        ("orders", "client_cert:orders")
    );
    assert_eq!(kind, MatchKind::SanUri);
    let (id, _, kind) = matched(resolve(&h, [0; 32], &[], &["billing.acme.test"], NOW));
    assert_eq!((id.as_str(), kind), ("billing", MatchKind::SanDns));
    let (id, _, kind) = matched(resolve(&h, SPKI, &[], &[], NOW));
    assert_eq!((id.as_str(), kind), ("billing", MatchKind::SpkiSha256));
    // Nothing that is listed: unmapped.
    assert!(matches!(
        resolve(
            &h,
            [0; 32],
            &["spiffe://acme/other"],
            &["other.acme.test"],
            NOW
        ),
        CertResolution::Unmapped
    ));
    // The strongest kind of the certificate's matches names the match.
    let (id, _, kind) = matched(resolve(&h, SPKI, &[], &["billing.acme.test"], NOW));
    assert_eq!((id.as_str(), kind), ("billing", MatchKind::SpkiSha256));
}

#[test]
fn two_rows_of_different_consumers_are_ambiguous() {
    let h = loaded(data());
    // The URI of `orders` and the key of `billing` on one certificate.
    assert!(matches!(
        resolve(&h, SPKI, &["spiffe://acme/orders"], &[], NOW),
        CertResolution::Ambiguous
    ));
    // Two entries of one consumer agree: not ambiguous.
    let (id, ..) = matched(resolve(&h, SPKI, &[], &["billing.acme.test"], NOW));
    assert_eq!(id, "billing");
    // The same value registered for two consumers is ambiguous too.
    let mut twice = data();
    let dup = entry(
        4,
        MatchKind::SanUri,
        b"spiffe://acme/orders",
        "billing",
        5_000,
    );
    twice.certs.insert(dup.id, dup);
    let h = loaded(twice);
    assert!(matches!(
        resolve(&h, [0; 32], &["spiffe://acme/orders"], &[], NOW),
        CertResolution::Ambiguous
    ));
}

#[test]
fn an_expired_entry_is_not_a_match() {
    let mut set = data();
    let short = entry(5, MatchKind::SanDns, b"short.acme.test", "orders", 2_000);
    set.certs.insert(short.id, short);
    let h = loaded(set);
    assert_eq!(
        matched(resolve(&h, [0; 32], &[], &["short.acme.test"], 1_999)).0,
        "orders"
    );
    for now in [2_000, 2_001] {
        assert!(
            matches!(
                resolve(&h, [0; 32], &[], &["short.acme.test"], now),
                CertResolution::Unmapped
            ),
            "expires_at is the first second it no longer matches ({now})"
        );
    }
    // An expired entry does not make a second consumer's match ambiguous.
    let mut set = data();
    let stale = entry(
        6,
        MatchKind::SanUri,
        b"spiffe://acme/orders",
        "billing",
        1_500,
    );
    set.certs.insert(stale.id, stale);
    let h = loaded(set);
    assert_eq!(
        matched(resolve(&h, [0; 32], &["spiffe://acme/orders"], &[], 1_600)).0,
        "orders"
    );
}

#[test]
fn a_revoked_fingerprint_is_refused_even_when_a_row_matches() {
    let mut set = data();
    set.denied.insert(Denied::cert(CERT), 4_000);
    let h = loaded(set);
    assert!(h.is_cert_revoked(&CERT, &[0; 32], NOW));
    // The row still names the certificate: the deny list is a separate check
    // that the policy makes first.
    assert!(matches!(
        resolve(&h, [0; 32], &["spiffe://acme/orders"], &[], NOW),
        CertResolution::Matched(_)
    ));
    assert!(!h.is_cert_revoked(&[1; 32], &[0; 32], NOW));
    // Past its `until` a hash no longer matters.
    assert!(!h.is_cert_revoked(&CERT, &[0; 32], 4_000));
}

#[test]
fn a_revoked_key_hash_refuses_a_renewed_certificate_of_the_same_key() {
    let mut set = data();
    set.denied.insert(Denied::spki(SPKI), 4_000);
    let h = loaded(set);
    // Another certificate (another fingerprint), the same key.
    assert!(h.is_cert_revoked(&[0x42; 32], &SPKI, NOW));
    assert!(!h.is_cert_revoked(&[0x42; 32], &[0x43; 32], NOW));
    // A certificate hash does not revoke a key, nor the reverse.
    let mut set = data();
    set.denied.insert(Denied::cert(SPKI), 4_000);
    let h = loaded(set);
    assert!(!h.is_cert_revoked(&[0x42; 32], &SPKI, NOW));
    assert!(h.is_cert_revoked(&SPKI, &[0x42; 32], NOW));
}

#[test]
fn one_check_gives_the_deny_list_before_the_entries_from_one_snapshot() {
    let uris = vec!["spiffe://acme/orders".to_string()];
    let none: Vec<String> = Vec::new();
    // Listed and denied: the deny list wins over the entry that matches.
    let mut set = data();
    set.denied.insert(Denied::cert(CERT), 4_000);
    let h = loaded(set);
    assert!(matches!(
        h.check_cert(&CERT, &[0; 32], &uris, &none, NOW),
        CertCheck::Revoked
    ));
    // Listed and not denied: what the entries say.
    assert_eq!(
        match h.check_cert(&[1; 32], &[0; 32], &uris, &none, NOW) {
            CertCheck::Resolved(found) => matched(found).0,
            CertCheck::Revoked => panic!("not denied"),
        },
        "orders"
    );
    // Past the `until` of the hash it no longer refuses.
    assert!(matches!(
        h.check_cert(&CERT, &[0; 32], &uris, &none, 4_000),
        CertCheck::Resolved(CertResolution::Matched(_))
    ));
    // Not listed: unmapped.
    assert!(matches!(
        h.check_cert(&[1; 32], &[0; 32], &none, &none, NOW),
        CertCheck::Resolved(CertResolution::Unmapped)
    ));
    // Before the first set nothing is denied and nothing is mapped.
    let empty = KeyHolder::new();
    assert!(matches!(
        empty.0.check_cert(&CERT, &[0; 32], &uris, &none, NOW),
        CertCheck::Resolved(CertResolution::Unmapped)
    ));
}

#[test]
fn a_shorter_time_from_the_set_does_not_shorten_what_the_node_remembers() {
    let h = KeyHolder::new();
    let mut set = data();
    set.denied.insert(Denied::cert(CERT), 4_000);
    h.0.apply_full(full(1, set), &mut ok, Instant::now())
        .unwrap();
    // A later set from a restored database lists the same hash with an
    // earlier time: the node keeps refusing until the later one.
    let mut earlier = data();
    earlier.denied.insert(Denied::cert(CERT), 2_000);
    let mut saved = None;
    h.0.apply_full(
        full(2, earlier),
        &mut |f: &Fence| {
            saved = Some(f.clone());
            true
        },
        Instant::now(),
    )
    .unwrap();
    assert_eq!(saved.unwrap().denied.get(&Denied::cert(CERT)), Some(&4_000));
    assert!(h.0.is_cert_revoked(&CERT, &[0; 32], 3_000));
    assert!(!h.0.is_cert_revoked(&CERT, &[0; 32], 4_000));
    // A later time from the set does extend it.
    let mut longer = data();
    longer.denied.insert(Denied::cert(CERT), 6_000);
    h.0.apply_full(full(3, longer), &mut ok, Instant::now())
        .unwrap();
    assert!(h.0.is_cert_revoked(&CERT, &[0; 32], 5_000));
}

#[test]
fn a_lower_generation_is_refused_and_the_old_set_stays() {
    let registry = CredentialRegistry::new();
    let h = registry.channel("partner-certs");
    let t = Instant::now();
    h.apply_full(full(5, data()), &mut ok, t).unwrap();
    let mut other = data();
    other.consumers.extend([consumer("zed")]);
    assert_eq!(
        h.apply_full(full(4, other), &mut ok, t).unwrap_err(),
        Nack::GenerationConflict
    );
    assert_eq!(h.held_state(), Some((1, 5)));
    assert_eq!(
        h.apply_full(full_in(0, 9, data()), &mut ok, t).unwrap_err(),
        Nack::EpochStale
    );
    assert!(matches!(
        resolve(&h, [0; 32], &["spiffe://acme/orders"], &[], NOW),
        CertResolution::Matched(_)
    ));
}

/// The same generation with another digest is refused as a conflict (the
/// rule is the one API-key sets follow), and a set that does not match its
/// own digest is invalid.
#[test]
fn the_same_generation_with_another_digest_is_a_generation_conflict() {
    let registry = CredentialRegistry::new();
    let h = registry.channel("partner-certs");
    let t = Instant::now();
    h.apply_full(full(5, data()), &mut ok, t).unwrap();
    let again = h.apply_full(full(5, data()), &mut ok, t).unwrap();
    assert!(again.unchanged);
    let mut other = data();
    other.consumers.extend([consumer("zed")]);
    assert_eq!(
        h.apply_full(full(5, other), &mut ok, t).unwrap_err(),
        Nack::GenerationConflict
    );
    let mut corrupt = full(6, data());
    corrupt.content_sha256[0] ^= 1;
    assert!(matches!(
        h.apply_full(corrupt, &mut ok, t),
        Err(Nack::SetInvalid(_))
    ));
    assert_eq!(h.held_state(), Some((1, 5)));
}

#[test]
fn a_key_set_keeps_its_kind() {
    let registry = CredentialRegistry::new();
    let h = registry.channel("partner-certs");
    let t = Instant::now();
    h.apply_full(full(1, data()), &mut ok, t).unwrap();
    let keys = SetData::default();
    assert!(matches!(
        h.apply_full(full(2, keys.clone()), &mut ok, t),
        Err(Nack::SetInvalid(_))
    ));
    assert!(matches!(
        h.apply_full(full_in(2, 1, keys), &mut ok, t),
        Err(Nack::SetInvalid(_))
    ));
    assert_eq!(h.kind(), Some(SetKind::ClientCert));
    // A delta of API-key content does not fit it.
    let mut after = data();
    after.consumers.extend([consumer("zed")]);
    let delta = Delta {
        epoch: 1,
        base_generation: 1,
        generation: 2,
        issued_at: NOW,
        upsert_credentials: vec![gateway_policy::credential_set::CredentialRecord {
            lookup_id: [4; 10],
            vk_version: 1,
            mac: [0; 32],
            consumer: Arc::from("orders"),
            expires_at: 3_000,
        }],
        result_sha256: after.digest(),
        ..Delta::default()
    };
    assert!(matches!(
        h.apply_delta(delta, &mut ok, t),
        Err(Nack::SetInvalid(_))
    ));
}

#[test]
fn a_delta_changes_entries_and_the_deny_list_of_a_client_cert_set() {
    let registry = CredentialRegistry::new();
    let h = registry.channel("partner-certs");
    let t = Instant::now();
    h.apply_full(full(1, data()), &mut ok, t).unwrap();
    // Add an entry, deny a hash, remove another entry by id.
    let added = entry(8, MatchKind::SanDns, b"new.acme.test", "orders", 5_000);
    let mut next = data();
    next.certs.remove(&[2; 10]);
    next.certs.insert(added.id, added.clone());
    next.denied.insert(Denied::cert(CERT), 4_000);
    let delta = Delta {
        epoch: 1,
        base_generation: 1,
        generation: 2,
        issued_at: NOW,
        upsert_certs: vec![added],
        remove_credentials: vec![[2; 10]],
        denied: vec![(Denied::cert(CERT), 4_000)],
        result_sha256: next.digest(),
        ..Delta::default()
    };
    let applied = h.apply_delta(delta, &mut ok, t).unwrap();
    assert_eq!((applied.generation, applied.entries), (2, 3));
    assert_eq!(
        matched(resolve(&h, [0; 32], &[], &["new.acme.test"], NOW)).0,
        "orders"
    );
    assert!(matches!(
        resolve(&h, [0; 32], &[], &["billing.acme.test"], NOW),
        CertResolution::Unmapped
    ));
    assert!(h.is_cert_revoked(&CERT, &[0; 32], NOW));
    // The consumers added by a delta read as client-certificate principals.
    let (_, qualified, _) = matched(resolve(&h, [0; 32], &[], &["new.acme.test"], NOW));
    assert_eq!(qualified, "client_cert:orders");
}

#[test]
fn the_fence_holds_the_deny_list_and_a_restart_cannot_bring_a_hash_back() {
    let h = KeyHolder::new();
    let mut set = data();
    set.denied.insert(Denied::cert(CERT), 4_000);
    set.denied.insert(Denied::spki(SPKI), 4_500);
    let mut saved = None;
    h.0.apply_full(
        full(3, set),
        &mut |f: &Fence| {
            saved = Some(f.clone());
            true
        },
        Instant::now(),
    )
    .unwrap();
    let saved = saved.unwrap();
    assert_eq!(saved.denied.get(&Denied::cert(CERT)), Some(&4_000));
    assert_eq!(saved.denied.get(&Denied::spki(SPKI)), Some(&4_500));

    // A new process, then a set from a database restored from a backup that
    // does not list the revocations: the node still refuses both hashes.
    let fresh = KeyHolder::new();
    fresh.0.restore(saved);
    assert_eq!(fresh.0.held_state(), None);
    let t = Instant::now();
    fresh.0.apply_full(full(4, data()), &mut ok, t).unwrap();
    assert!(fresh.0.is_cert_revoked(&CERT, &[0; 32], NOW));
    assert!(fresh.0.is_cert_revoked(&[0; 32], &SPKI, NOW));
    // Once the time of a hash has passed it leaves the fence at the next
    // message.
    let later = FullSet {
        issued_at: 4_100,
        ..full(5, data())
    };
    let mut written = None;
    fresh
        .0
        .apply_full(
            FullSet {
                content_sha256: {
                    let mut d = data();
                    d.prune(4_100);
                    d.digest()
                },
                ..later
            },
            &mut |f: &Fence| {
                written = Some(f.clone());
                true
            },
            t,
        )
        .unwrap();
    let written = written.unwrap();
    assert!(!written.denied.contains_key(&Denied::cert(CERT)));
    assert!(written.denied.contains_key(&Denied::spki(SPKI)));
}

#[test]
fn the_fence_of_every_set_in_the_registry_carries_its_deny_list() {
    let registry = CredentialRegistry::new();
    let h = registry.channel("partner-certs");
    let mut set = data();
    set.denied.insert(Denied::cert(CERT), 4_000_000_000);
    let mut file = BTreeMap::new();
    h.apply_full(
        full(2, set),
        &mut |f: &Fence| {
            file = registry.fences_with("partner-certs", f);
            true
        },
        Instant::now(),
    )
    .unwrap();
    assert_eq!(file["partner-certs"].denied.len(), 1);
    // A handle that holds nothing but a deny list is not idle: its fence is
    // still written.
    let restarted = CredentialRegistry::new();
    restarted
        .try_channel("partner-certs")
        .unwrap()
        .restore(file["partner-certs"].clone());
    let again = restarted.fences_with("other", &Fence::default());
    assert!(again.contains_key("partner-certs"));
}

#[test]
fn an_entry_listed_again_after_its_revocation_is_dropped_as_resurrected() {
    let h = KeyHolder::new();
    let t = Instant::now();
    let mut revoked = data();
    revoked.certs.remove(&[1; 10]);
    revoked.tombstones.insert([1; 10], 3_000);
    h.0.apply_full(full(1, revoked), &mut ok, t).unwrap();
    // A later set lists the id as active and no longer lists the tombstone.
    let applied = h.0.apply_full(full(2, data()), &mut ok, t).unwrap();
    assert_eq!(applied.resurrected, 1);
    assert!(matches!(
        resolve(&h.0, [0; 32], &["spiffe://acme/orders"], &[], NOW),
        CertResolution::Unmapped
    ));
}

/// A handle that outlives the registry that made it.
struct KeyHolder(
    Arc<KeySetHandle>,
    #[allow(dead_code)] Box<CredentialRegistry>,
);

impl std::ops::Deref for KeyHolder {
    type Target = KeySetHandle;

    fn deref(&self) -> &KeySetHandle {
        &self.0
    }
}

impl KeyHolder {
    fn new() -> Self {
        let registry = Box::new(CredentialRegistry::new());
        Self(registry.channel("partner-certs"), registry)
    }
}
